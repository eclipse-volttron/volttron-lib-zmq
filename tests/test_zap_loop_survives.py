"""The ZAP authentication loop must survive a failed authentication.

Before the fix, the first connection with a key not in the credential store raised out of the loop (KeyError from the
store, then NameError in the dead failure branch), the greenlet died, and the platform authenticated nothing more.
"""

import types

import gevent
import pytest
import zmq.green as zmq

from volttron.auth.zap.zap_authenticator import ZapAuthenticator
from volttron.messagebus.zmq.keystore import encode_key


class FakeStore:
    """Returns a credential for known keys; raises KeyError for unknown ones, as the real store does."""

    def __init__(self):
        self.known = {}  # encoded public key -> identity

    def add(self, public_z85, identity):
        self.known[encode_key(public_z85)] = identity

    def retrieve_credentials(self, *, publickey, domain=None, address=None):
        if publickey in self.known:
            return types.SimpleNamespace(identity=self.known[publickey])
        raise KeyError(publickey)


@pytest.fixture
def server():
    ctx = zmq.Context.instance()
    store = FakeStore()
    auth = ZapAuthenticator(options=types.SimpleNamespace(auth_enabled=True), credentials_store=store)
    gevent.sleep(0.1)
    srv_pub, srv_sec = zmq.curve_keypair()
    sock = ctx.socket(zmq.ROUTER)
    sock.curve_server = True
    sock.curve_secretkey = srv_sec
    sock.zap_domain = b"vip"
    port = sock.bind_to_random_port("tcp://127.0.0.1")
    yield types.SimpleNamespace(ctx=ctx, store=store, auth=auth, srv_pub=srv_pub, addr=f"tcp://127.0.0.1:{port}")
    auth.stop()
    sock.close(linger=0)


def test_known_key_authenticates(server):
    pub, sec = zmq.curve_keypair()
    server.store.add(pub, "agent.known")
    # Drive one ZAP request directly to assert the result, independent of socket timing.
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(pub)) == "agent.known"


def test_unknown_key_returns_none_not_raises(server):
    pub, sec = zmq.curve_keypair()
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(pub)) is None


def test_loop_survives_an_unknown_key_and_keeps_serving(server):
    known_pub, known_sec = zmq.curve_keypair()
    server.store.add(known_pub, "agent.known")

    greenlet = server.auth._zap_greenlet
    assert not greenlet.dead

    # A ZAP request for an unknown key, delivered the way libzmq delivers one, must not end the loop.
    unknown_pub, _ = zmq.curve_keypair()
    zap = server.ctx.socket(zmq.DEALER)
    zap.connect("inproc://zeromq.zap.01")
    zap.send_multipart([b"", b"1.0", b"rid", b"vip", b"127.0.0.1:5000", b"", b"CURVE", unknown_pub])
    gevent.sleep(0.3)
    assert not greenlet.dead, getattr(greenlet, "exception", None)

    # The loop still answers afterward: a known key authenticates.
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(known_pub)) == "agent.known"
    gevent.sleep(0.1)
    assert not greenlet.dead
    zap.close(linger=0)
