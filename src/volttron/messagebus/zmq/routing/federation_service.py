import json
import logging
import time
from pathlib import Path
from typing import Dict

import gevent
import httpx2
from httpx2 import HTTPError
from watchdog.events import FileSystemEventHandler
from watchdog_gevent import Observer

from volttron.client.known_identities import PLATFORM
from volttron.messagebus.zmq.routing import RoutingService
from volttron.server.server_options import ServerOptions
from volttron.types import MessageBus
from volttron.types.auth.auth_credentials import VolttronCredentials
from volttron.types.auth.auth_service import AuthService

_log = logging.getLogger(__name__)

DEFAULT_GROUP = "default"
DEFAULT_RETRY_PERIOD = 30  # seconds
# Fallback only: how often federation_config.json is polled when the watchdog observer cannot be started
CONFIG_POLL_INTERVAL = 5  # seconds
logging.getLogger("httpcore2.http11").setLevel(logging.WARNING)
logging.getLogger("httpcore2.connection").setLevel(logging.WARNING)


class _PlatformInstance:
    """Represents a connected remote VOLTTRON platform"""

    def __init__(self, platform_id: str, address: str, public_credentials: str, group: str = DEFAULT_GROUP):
        self.platform_id = platform_id
        self.address = address
        self.public_credentials = public_credentials
        self.group = group

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization"""
        return {
            "id": self.platform_id,
            "address": self.address,
            "public_credentials": self.public_credentials,
            "group": self.group
        }

    @classmethod
    def from_dict(cls, data: dict) -> '_PlatformInstance':
        """Create instance from dictionary"""
        return cls(
            platform_id=data["id"],
            address=data["address"],
            public_credentials=data["public_credentials"],
            group=data.get("group", DEFAULT_GROUP)
        )


class FederationService:
    """
    class that manages connections between multiple VOLTTRON platforms.
    Enables cross-platform message routing and RPC calls.
    """

    def __init__(self, options: ServerOptions, auth_service: AuthService, routing_service: RoutingService,
                 messagebus: MessageBus, enable_cache=True, **kwargs):

        self._options = options
        self._auth_service = auth_service
        self._routing_service = routing_service
        self._messagebus = messagebus
        self._registered_platforms: Dict[str, _PlatformInstance] = {}
        self._registry_url = None
        self._httpx_client = httpx2.Client(timeout=10.0)
        self._federation_config_path = Path(self._options.volttron_home) / "federation_config.json"
        self._federation_enabled = self._options.enable_federation
        self._retry_period = DEFAULT_RETRY_PERIOD
        self._registry_connection_successful = False
        self._registry_last_attempt = 0
        self._enable_cache = enable_cache
        # platform-lookup service is optional. Without it (file-only mode) peers are read from
        # federation_config.json, which belongs to the operator: the service reads it but never writes it,
        # except to create an empty one when none exists. Must be decided before _load_config() runs.
        self._file_only = not options.federation_url
        # Platforms whose connections have been applied from federation_config.json
        self._federation_platforms = {}
        # Config watcher: watchdog observer, or a polling greenlet if the observer cannot be started
        self._federation_observer = None
        self._config_poll_greenlet = None
        # Load any existing federation configuration
        self._load_config()

        self._registry_url = options.federation_url.split('#')[0] if options.federation_url else None
        # record of greenlets that handle replay from cache. one per external server
        self.cache_publisher_greenlets = {}  # {server_address: greenlet}
        # stop event for the cache_publisher_greenlets
        self.stop_events = {}  # {server_address: stop event}
        # Register the on_connect callback with Router
        self._routing_service.register("on_connect", self.on_connect)
        self._routing_service.register("on_temp_disconnect", self.on_temp_disconnect)
        self._routing_service.register("on_disconnect", self.on_disconnect)
        # Separate hook fired on transient EAGAIN backpressure (platform
        # remains CONNECTED). Reuses on_connect() since it is idempotent -
        # only (re)spawns the cache publisher greenlet if one isn't already
        # running - but is registered independently from "on_connect" so that
        # PubSubService's subscription resync (also driven by "on_connect")
        # does not get triggered by a mere backpressure blip.
        self._routing_service.register("on_cache_replay_needed", self.on_connect)
        # Register self with platform look up service and periodically poll for changes in federated volttron instances
        self._start_federation()

        # Setup federation file watcher. Connections are only created from federation_config.json, so this is
        # needed in both modes; _setup_federation_watcher falls back to polling if the observer fails.
        self._setup_federation_watcher()

        if self._federation_enabled and not self._registry_url:
            # File-only mode: no registry to trigger a config write, so connect to the peers
            # already listed in federation_config.json now.
            gevent.spawn(self.process_federation_config)

    def _load_config(self):
        """Load federation configuration from file.

        In registry mode the stored platforms seed self._registered_platforms. In file-only mode the file is
        only read by process_federation_config(), so nothing is loaded here and the file is never rewritten.
        """
        if not self._federation_config_path.exists():
            _log.info("No federation configuration file found, creating new configuration")
            self._save_config()
            return

        if self._file_only:
            return

        try:
            config = json.loads(self._federation_config_path.read_text())

            # Load platforms from config
            platforms_data = config.get('platforms', [])
            for platform_data in platforms_data:
                try:
                    platform = _PlatformInstance.from_dict(platform_data)
                    self._registered_platforms[platform.platform_id] = platform
                except Exception as e:
                    _log.error(f"Error loading platform from config: {e}")

            _log.info(f"Loaded federation configuration with {len(self._registered_platforms)} platforms")
        except Exception as e:
            _log.error(f"Error loading federation config: {e}")
            # Registry mode only: the registry repopulates the file, so start from a fresh one
            self._save_config()

    def _save_config(self):
        """Save federation configuration to file.

        In file-only mode the file belongs to the operator; the service only creates it when missing.
        """
        if self._file_only and self._federation_config_path.exists():
            return
        try:
            config = {
                'registry_url': self._registry_url,
                'platforms': [platform.to_dict()
                              for platform in self._registered_platforms.values()
                              if platform.platform_id != self._options.instance_name]
            }

            self._federation_config_path.write_text(json.dumps(config, indent=2))
            _log.debug("Saved federation configuration")
        except Exception as e:
            _log.error(f"Error saving federation config: {e}")

    def _start_federation(self):

        if self._federation_enabled:
            # self._federation_bridge = self._messagebus.create_federation_bridge()
            # if not self._federation_bridge:
            #     _log.error("Federation bridge not available, cannot start federation service")
            #     return

            # If we have a registry URL, register and discover platforms
            if self._registry_url:
                # Schedule registration with retry mechanism
                self._registry_greenlet = gevent.spawn(self._registry_connection_loop)
            else:
                # No registry: peers come only from federation_config.json (processed after init;
                # credentials are registered when each connection is added)
                _log.info(f"No federation-url configured. Federating with peers listed in "
                          f"{self._federation_config_path}")

    def _registry_connection_loop(self):
        """Periodically try to register and get platforms from the registry"""
        while True:
            try:
                if not self._registry_connection_successful:
                    # Handle registration only if not successful yet
                    self._registry_connection_successful = self._attempt_registration()
                else:
                    # If already registered, just update platform list
                    self._discover_platforms()
            except Exception as e:
                _log.error(f"Error in registry connection loop: {e}")
                self._registry_connection_successful = False

            # Sleep before next attempt
            self._registry_last_attempt = time.time()
            gevent.sleep(self._retry_period)

    def _attempt_registration(self) -> bool:
        """Try to register with federation registry"""
        if not self._registry_url:
            return False

        _log.debug(f"Attempting to register with federation registry at {self._registry_url}")
        success = self.register_with_federation(self._registry_url, self._options.federation_password)

        if success:
            # register_with_federation() already performs the initial platform discovery
            _log.info("Successfully registered with federation registry")
        else:
            _log.warning(f"Failed to register with registry, will retry in {self._retry_period} seconds")

        return success

    def _discover_platforms(self):
        """Discover platforms and manage connections"""
        count = self.discover_and_register_platforms()
        _log.debug(f"Platform discovery found {count} platforms")

    def shutdown(self, **kwargs):
        """Handle shutdown tasks"""
        _log.info(f"Stopping Federation Service")
        if self._federation_observer is not None:
            self._federation_observer.stop()
            self._federation_observer.join()
        if self._config_poll_greenlet is not None:
            self._config_poll_greenlet.kill()

        # Stop connection loop greenlet
        if hasattr(self, '_registry_greenlet'):
            self._registry_greenlet.kill()
        # TODO - should we just disconnect from federation servers or completely remove all entries and rebuild
        #  federation entries from platform lookup on next startup
        # If registered with a federation registry, attempt to unregister
        if self._registry_url and self._options.instance_name and self._registry_connection_successful:
            try:
                self._httpx_client.delete(
                    f"{self._registry_url}/platform/{self._options.instance_name}",
                    headers={
                        "accept": "application/json",
                        "Registration-Password": self._options.federation_password
                    }
                )
                _log.info(f"Unregistered from federation registry at {self._registry_url}")
            except Exception as e:
                _log.error(f"Failed to unregister from federation registry: {e}")

        # Close httpx client
        self._httpx_client.close()

        # Disconnect from all platforms
        self._disconnect_all_platforms()

        # Save final state to configuration (no-op in file-only mode)
        self._save_config()
        _log.info("Completed shutdown of federation service")

    def register_with_federation(self, registry_url: str, federation_password: str) -> bool:
        """
        Register this platform with a federation registry.

        :param registry_url: URL of the federation registry service
        :return: True if registration was successful
        """
        self._registry_url = registry_url

        # Determine platform ID
        local_platform_id = self._options.instance_name
        if not local_platform_id:
            _log.error("Cannot register with federation: no platform ID available")
            return False

        # Get our platform's address
        if not self._options.address or len(self._options.address) == 0:
            _log.error("Cannot register with federation: no platform address available")
            return False

        # Use the first address as our externally reachable address
        platform_address = self._options.address[0]

        # Must be reachable by other platforms and accepted by the platform-lookup service,
        # which only allows tcp:// and ipc:// (inproc:// is process-local and unusable remotely).
        if not platform_address.startswith(('tcp://', 'ipc://')):
            _log.error(f"Invalid address format for federation: {platform_address}")
            _log.error("Address should start with tcp:// or ipc://")
            return False

        # Get our platform's public credentials using auth service
        public_credentials = None
        try:
            # Use auth_service directly instead of VIP
            public_credentials = self._auth_service.get_credentials(identity=PLATFORM).get_public_part()
            if not public_credentials:
                _log.error("Auth service returned empty platform public key")
        except Exception as e:
            _log.error(f"Error getting platform public key from auth service: {e}")

        if not public_credentials:
            _log.error("Cannot register with federation: no public credential available")
            return False

        # Register our platform with the federation registry
        _log.info(f"Registering platform {local_platform_id} with federation registry at {registry_url}")
        registration_data = {
            "address": platform_address,
            "group": DEFAULT_GROUP,  # Default group can be customized
            "id": local_platform_id,
            "public_credentials": public_credentials,  # Match API field name
        }

        try:
            # Post our platform to the registry
            response = self._httpx_client.post(
                f"{registry_url}/platform",
                headers={
                    "accept": "application/json",
                    "Content-Type": "application/json",
                    "Registration-Password": federation_password
                },
                json=registration_data,
                timeout=5.0  # Short timeout for responsiveness
            )
            response.raise_for_status()
            _log.info(f"Successfully registered with federation registry: {response.text}")

            # Save the configuration with registry URL
            self._save_config()

            # Discover and connect to other platforms
            return self.discover_and_register_platforms() >= 0

        except HTTPError as e:
            status_code = e.response.status_code if hasattr(e, 'response') else "unknown"
            _log.error(f"HTTP error registering with federation registry (status {status_code}): {e}")
            return False
        except Exception as e:
            _log.error(f"Failed to register with federation registry: {e}")
            return False

    def discover_and_register_platforms(self) -> int:
        """
        Discover platforms from platform lookup service, register remote platform credentials with
        local auth service(which  persists the remote server credentials in credential store), and save the remote
        platform details in federation config

        :return: Number of platforms registered, -1 if error
        """
        if not self._registry_url:
            _log.error("Cannot discover platforms: no registry URL configured")
            return -1

        try:
            # Get list of platforms from registry
            response = self._httpx_client.get(
                f"{self._registry_url}/platforms",
                headers={
                    "accept": "application/json",
                    "Registration-Password": self._options.federation_password
                },
                timeout=5.0  # Short timeout for responsiveness
            )
            response.raise_for_status()
            platforms_data = response.json()

            connected_count = 0
            local_platform_id = self._options.instance_name

            # Process each platform
            for platform_data in platforms_data:
                # Skip ourselves
                if platform_data["id"] == local_platform_id:
                    continue

                platform_id = platform_data["id"]

                try:
                    # Check if we already have this platform
                    if platform_id in self._registered_platforms:
                        existing_platform = self._registered_platforms[platform_id]

                        # Check if anything has changed that requires reconnection
                        if (existing_platform.address != platform_data["address"] or
                                existing_platform.public_credentials != platform_data["public_credentials"]):

                            _log.info(f"Platform {platform_id} details changed, reconnecting")
                            # Disconnect existing connection
                            try:
                                self._disconnect_platform(existing_platform)
                            except:
                                _log.warning(f"Error disconnecting from platform {platform_id} before update")

                            # Create updated platform instance
                            platform = _PlatformInstance(
                                platform_id=platform_id,
                                address=platform_data["address"],
                                public_credentials=platform_data["public_credentials"],
                                group=platform_data.get("group", DEFAULT_GROUP)
                            )

                            # Store updated platform
                            self._registered_platforms[platform_id] = platform

                            # register updated platform details
                            self._auth_service.register_remote_platform(platform.platform_id,
                                                                        platform.public_credentials)
                            connected_count += 1
                        else:
                            # Platform exists with same details, just count it
                            connected_count += 1
                    else:
                        # New platform discovered
                        _log.info(f"Discovered new platform: {platform_id}")

                        # Create _PlatformInstance object
                        platform = _PlatformInstance(
                            platform_id=platform_id,
                            address=platform_data["address"],
                            public_credentials=platform_data["public_credentials"],
                            group=platform_data.get("group", DEFAULT_GROUP)
                        )

                        # Store in our registry
                        self._registered_platforms[platform_id] = platform

                        # Register
                        _log.info(f"Registering federated platform: {platform_id} at {platform.address}")
                        self._auth_service.register_remote_platform(platform.platform_id,
                                                                    platform.public_credentials)
                        connected_count += 1
                except Exception as e:
                    _log.error(f"Error processing platform {platform_id}: {e}")

            # Save updated configuration
            self._save_config()

            return connected_count

        except HTTPError as e:
            status_code = e.response.status_code if hasattr(e, 'response') else "unknown"
            _log.error(f"HTTP error discovering platforms (status {status_code}): {e}")
            return -1
        except Exception as e:
            _log.error(f"Failed to discover platforms: {e}")
            return -1

    def _disconnect_platform(self, platform: _PlatformInstance):
        """Disconnect from a specific platform"""
        self._routing_service.disconnect_external_instances(platform.platform_id)

    def _disconnect_all_platforms(self):
        """Stop cache replay for every platform connected from the federation config.

        Sockets themselves are closed by RoutingService.shutdown().
        """
        # _federation_platforms holds the applied connections in both modes. Cache replay state is keyed by
        # platform id (RoutingService calls on_connect with the instance name), not by address.
        for platform_id in list(self._federation_platforms.keys()):
            try:
                self.on_disconnect(platform_id)
            except Exception as e:
                _log.error(f"Error disconnecting from platform {platform_id}: {e}")

    def _setup_federation_watcher(self):
        """Watch federation_config.json for changes.

        Connections are only created from this file (registry discovery writes it; operators edit it in
        file-only mode). If the watchdog observer cannot be started, fall back to polling the file rather than
        leaving federation with no way to pick up changes.
        """
        try:
            self._federation_observer = Observer()
            handler = FederationConfigHandler(self)

            # Watch the VOLTTRON_HOME directory for federation_config.json changes
            watch_dir = str(self._federation_config_path.parent)
            self._federation_observer.schedule(handler, watch_dir, recursive=False)
            self._federation_observer.start()

            _log.info(f"Federation config watcher started for: {self._federation_config_path}")

        except Exception as e:
            _log.error(f"Failed to setup federation config watcher: {e}. Polling {self._federation_config_path} "
                       f"every {CONFIG_POLL_INTERVAL}s instead")
            self._federation_observer = None
            self._config_poll_greenlet = gevent.spawn(self._poll_federation_config)

    @staticmethod
    def _config_signature(path: Path):
        """Return (mtime_ns, size) of the file, or None if it does not exist"""
        try:
            stat = path.stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    def _poll_federation_config(self):
        """Fallback for the watchdog observer: process the config whenever the file changes"""
        last = self._config_signature(self._federation_config_path)
        while True:
            gevent.sleep(CONFIG_POLL_INTERVAL)
            current = self._config_signature(self._federation_config_path)
            if current != last:
                last = current
                try:
                    self.process_federation_config()
                except Exception as e:
                    _log.error(f"Error processing federation config: {e}")

    def process_federation_config(self):
        """Process federation config file changes called by file watcher/observer"""
        # try:
        if not self._federation_config_path.exists():
            _log.debug("Federation config file does not exist, clearing all federation connections")
            self._clear_all_federation_connections()
            return

        try:
            with open(self._federation_config_path, 'r') as f:
                config_data = json.load(f)
        except (OSError, ValueError) as e:
            # file may be hand edited / partially written; keep existing connections
            _log.error(f"Unable to read federation config {self._federation_config_path}: {e}")
            return

        platforms = config_data.get('platforms', []) if isinstance(config_data, dict) else []
        valid = []
        for p in platforms:
            if isinstance(p, dict) and all(k in p for k in ('id', 'address', 'public_credentials')):
                valid.append(p)
            else:
                _log.error(f"Ignoring invalid federation config entry (needs id, address, public_credentials): {p}")

        _log.debug(f"Processing federation config with {len(valid)} platforms")
        # Compare with current platforms and update connections
        self._update_federation_connections(valid)

    def _update_federation_connections(self, new_platforms_list):
        """Update federation connections based on config changes"""
        # Convert current platforms dict to set of IDs for comparison
        _log.debug("_update_federation_connections")

        current_platform_ids = set(self._federation_platforms.keys())

        # Convert new platforms list to dict for easier processing
        new_platforms_dict = {platform['id']: platform for platform in new_platforms_list}
        new_platform_ids = set(new_platforms_dict.keys())

        # Check for duplicate IDs in the list
        if len(new_platforms_list) != len(new_platforms_dict):
            _log.warning("Duplicate platform IDs found in federation config, duplicates will be ignored")

        # Platforms to remove
        to_remove = current_platform_ids - new_platform_ids
        for platform_id in to_remove:
            _log.info(f"Removing federation connection to platform: {platform_id}")
            self._remove_federation_connection(platform_id)

        # Platforms to add or update
        for platform_id, platform_config in new_platforms_dict.items():
            if platform_id not in self._federation_platforms:
                # New platform
                _log.info(f"Adding new federation connection to platform: {platform_id}")
                self._add_federation_connection(platform_id, platform_config)
            else:
                # Check if platform config changed (especially public_credentials)
                current_config = self._federation_platforms[platform_id]
                if self._platform_config_changed(current_config, platform_config):
                    _log.info(f"Platform config changed for {platform_id}, refreshing connection")
                    self._refresh_federation_connection(platform_id, platform_config)

        # Update our tracking - convert list back to dict for internal storage
        self._federation_platforms = new_platforms_dict.copy()

    @staticmethod
    def _platform_config_changed(old_config, new_config):
        """Check if platform configuration has changed"""
        # Check key fields that would require connection refresh
        key_fields = ['address', 'public_credentials', 'group']
        for field in key_fields:
            if old_config.get(field) != new_config.get(field):
                return True
        return False

    def _add_federation_connection(self, platform_id, platform_config):
        """Add a new federation connection"""
        # try:
        # Extract connection details
        address = platform_config['address']
        public_credentials = platform_config['public_credentials']

        _log.info(f"Creating federation connection: {platform_id} -> {address}")

        if self._file_only:
            # With a registry, discovery already registered the credentials. In file-only mode
            # do it here so the remote platform is accepted by the local auth service.
            try:
                self._auth_service.register_remote_platform(platform_id, public_credentials)
            except Exception as e:
                _log.error(f"Failed to register credentials for {platform_id}: {e}")
                return

        our_creds: VolttronCredentials = self._auth_service.get_credentials(identity=PLATFORM)
        success = self._routing_service.add_external_route(
            platform_id=platform_id,
            address=address,
            public_key=public_credentials,
            our_credentials=our_creds
        )

        if success:
            _log.info(f"#################FEDERATION CONNECTION ESTABLISHED to {platform_id} at {address}")
        else:
            _log.error(f"Failed to establish federation connection to {platform_id}")

    def _remove_federation_connection(self, platform_id):
        """Remove a federation connection"""
        # try:
        if hasattr(self, '_routing_service') and self._routing_service:
            self._routing_service.remove_external_route(platform_id)

        if platform_id in self._federation_platforms:
            del self._federation_platforms[platform_id]

        _log.info(f"Federation connection removed for platform: {platform_id}")

        # except Exception as e:
        #     _log.error(f"Error removing federation connection for {platform_id}: {e}")

    def _refresh_federation_connection(self, platform_id, new_config):
        """Refresh an existing federation connection"""
        # Remove old connection and add new one
        self._remove_federation_connection(platform_id)
        self._add_federation_connection(platform_id, new_config)

    def _clear_all_federation_connections(self):
        """Clear all federation connections"""
        platform_ids = list(self._federation_platforms.keys())
        for platform_id in platform_ids:
            self._remove_federation_connection(platform_id)

    @staticmethod
    def print_call_hierarchy():
        import inspect
        stack = inspect.stack()
        for frame in stack[1:]:  # Skip the current function
            print(f"Function: {frame.function}, File: {frame.filename}, Line: {frame.lineno}")

    def on_connect(self, server_address):
        """Handle server connection and spawn greenlet for publishing cached messages.

        Safe to call repeatedly/redundantly for the same server_address.
        Example:
        1. It can be invoked by a genuine reconnect
        2. Can be called using  on_cache_replay_needed event from
        RoutingService.send_external() after transient EAGAIN backpressure. EAGAIN could happens both replay greenlet
        is already alive or when there was no live replay greenlet (say there was never a true disconnect event for
        the external instance)

        If a cache publisher greenlet is already alive for this address, it is left
        alone - it already reads from the cache in a loop until empty, so it
        will naturally pick up any newly cached message. Only spawn a new one if
        there isn't one running, avoiding thrashing (repeated kill + 10s startup
        delay) on bursts of on_cache_replay_needed
        """
        if self._enable_cache:
            existing = self.cache_publisher_greenlets.get(server_address)
            if existing is not None and not existing.dead:
                _log.debug(f"[FederationService] Cache publisher already running for {server_address}; "
                           f"not spawning another one.")
                return

            # Spawn a greenlet to publish cached messages
            _log.info(f"[FederationService] Spawning cache publisher for {server_address}")
            stop_event = gevent.event.Event()
            self.stop_events[server_address] = stop_event
            greenlet = gevent.spawn(self._publish_messages_from_cache, server_address)
            # Sleep so that spawned greenlet gets a turn
            gevent.sleep(0.1)
            self.cache_publisher_greenlets[server_address] = greenlet

    def _publish_messages_from_cache(self, server_address):
        """Publish messages from cache in batches and cleanly terminate."""

        _log.debug(f"[FederationService] Cache publishing started for {server_address}")
        gevent.sleep(10)  # give subscribers timr to start on remote server
        while True:
            if self.stop_events[server_address].is_set():
                _log.debug(f"[FederationService] stop event set for  {server_address}. Terminating cache publisher.")
                return

            # Read up to 10 messages from the cache for this server
            messages = self._routing_service.message_cache.read_from_cache(server_address, 10)

            if not messages:
                # No messages left in cache; terminate the greenlet
                _log.debug(
                    f"[FederationService] No messages left in cache for {server_address}. Terminating cache publisher.")
                return

            # Simulate publishing messages (using Router's send_message method)
            _log.debug(f"[FederationService] Publishing {len(messages)} messages to {server_address}")
            delete_from_cache = []
            stopped = False
            for message, cached_time in messages:
                frames: list = json.loads(message)
                msg = frames[-1]
                msg["headers"]["CACHED_TIMESTAMP"] = cached_time
                success = self._routing_service.send_external(server_address, frames)
                if success:
                    # Only remove messages from the cache once we know they were
                    # actually delivered.
                    delete_from_cache.append(cached_time)
                else:
                    # Send failed (platform disconnected again mid-replay, or
                    # still hitting backpressure). Leave this message and
                    # everything after it in the cache (preserving order) and
                    # stop processing the rest of this batch. We do NOT
                    # terminate the greenlet here: loop back to the top of the
                    # outer while loop instead. If this was a genuine
                    # disconnect, the monitor socket's on_temp_disconnect/
                    # on_disconnect handler will (asynchronously) set
                    # stop_events for this server, and the check at the top of
                    # the outer loop will catch it on the next iteration and
                    # exit cleanly - no busy-spin risk. If it was transient,
                    # the next iteration's read_from_cache will pick this same
                    # message back up and retry it after the loop's normal
                    # gevent.sleep(1) backoff.
                    _log.warning(f"[FederationService] Failed to replay cached message to {server_address}; "
                                 f"will retry remaining cached messages next iteration.")
                    break
                if self.stop_events[server_address].is_set():
                    _log.debug(f"[FederationService] stop event set for  {server_address}. exit replay loop.")
                    stopped = True
                    break
            # Delete only the successfully published messages from cache
            if delete_from_cache:
                self._routing_service.message_cache.delete_from_cache(server_address, delete_from_cache)

            if stopped:
                _log.debug(f"[FederationService] Terminating cache publisher for {server_address} "
                           f"(stop event set).")
                return

            # Yield control to other greenlets
            gevent.sleep(1)

    def on_temp_disconnect(self, server_address):
        # If federation cache is disabled, self.stpop_events and self.cache_publisher_greenlets will be empty
        if server_address in self.stop_events:
            _log.info(f"[FederationService] Setting stop event for {server_address}")
            self.stop_events[server_address].set()

    def on_disconnect(self, server_address):
       # If federation cache is disabled, self.stpop_events and self.cache_publisher_greenlets will be empty
        if server_address in self.stop_events:
            _log.info(f"[FederationService] Setting stop event for {server_address}")
            self.stop_events[server_address].set()
        if server_address in self.cache_publisher_greenlets:
            _log.info(f"[FederationService] Waiting for all cache publish greenlets to finish")
            self.cache_publisher_greenlets[server_address].join()


class FederationConfigHandler(FileSystemEventHandler):
    """Handles federation_config.json file changes"""

    def __init__(self, federation_service: FederationService):
        super().__init__()
        self.federation_service = federation_service

    def on_modified(self, event):
        if not event.is_directory and event.src_path.endswith('federation_config.json'):
            _log.debug(f"Federation config modified: {event.src_path}")
            # Add small delay to ensure file write is complete
            gevent.sleep(0.1)
            self.federation_service.process_federation_config()

    def on_created(self, event):
        if not event.is_directory and event.src_path.endswith('federation_config.json'):
            _log.debug(f"Federation config created: {event.src_path}")
            gevent.sleep(0.1)
            self.federation_service.process_federation_config()

    def on_deleted(self, event):
        # process_federation_config() clears all federation connections when the file is missing
        if not event.is_directory and event.src_path.endswith('federation_config.json'):
            _log.debug(f"Federation config deleted: {event.src_path}")
            self.federation_service.process_federation_config()

    def on_moved(self, event):
        # Atomic saves (write a temp file, then rename it over the target) only produce a move event.
        # Moving the config away is handled like a delete; process_federation_config() checks which it is.
        dest_path = str(getattr(event, 'dest_path', '') or '')
        src_path = str(event.src_path)
        if not event.is_directory and (dest_path.endswith('federation_config.json')
                                       or src_path.endswith('federation_config.json')):
            _log.debug(f"Federation config moved: {src_path} -> {dest_path}")
            self.federation_service.process_federation_config()
