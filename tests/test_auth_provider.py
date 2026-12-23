import asyncio
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy import text

from garmin_mcp.auth.provider import ACCESS_TTL_S, REFRESH_TTL_S, GarminOAuthProvider, LoginExpired
from garmin_mcp.shared import users
from garmin_mcp.shared.db import User, init_db, make_engine

CLIENT = OAuthClientInformationFull(client_id="claude", redirect_uris=["http://localhost:3000/callback"])
PARAMS = AuthorizationParams(state="xyz", scopes=["garmin"], code_challenge="challenge",
                             redirect_uri="http://localhost:3000/callback",
                             redirect_uri_provided_explicitly=True, resource="https://garmin.test/mcp")


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def setup(tmp_path):
    factory = init_db(make_engine(f"sqlite:///{tmp_path / 'auth.db'}"))
    with factory() as orm:
        user = User(name="sam")
        orm.add(user)
        orm.commit()
        uid = user.id
    clock = Clock()
    provider = GarminOAuthProvider(factory, "https://garmin.test", now=clock)
    asyncio.run(provider.register_client(CLIENT))
    return provider, factory, uid, clock


def run(coro):
    return asyncio.run(coro)


def login(provider, uid) -> str:
    """authorize -> (user logs in) -> code from the redirect."""
    url = run(provider.authorize(CLIENT, PARAMS))
    request_id = parse_qs(urlparse(url).query)["request"][0]
    redirect = provider.complete_login(request_id, uid)
    query = parse_qs(urlparse(redirect).query)
    assert query["state"] == ["xyz"]
    return query["code"][0]


def tokens_for(provider, uid):
    code = login(provider, uid)
    return run(provider.exchange_authorization_code(CLIENT, run(provider.load_authorization_code(CLIENT, code))))


def test_registered_client_is_found(setup):
    provider, *_ = setup
    assert run(provider.get_client("claude")).client_id == "claude"
    assert run(provider.get_client("nobody")) is None


def test_authorize_sends_the_browser_to_our_login_page(setup):
    provider, *_ = setup
    url = run(provider.authorize(CLIENT, PARAMS))
    assert url.startswith("https://garmin.test/login?request=")


def test_code_carries_the_user_and_works_once(setup):
    provider, _, uid, _ = setup
    code = login(provider, uid)
    loaded = run(provider.load_authorization_code(CLIENT, code))
    assert loaded.subject == str(uid) and loaded.resource == "https://garmin.test/mcp"
    run(provider.exchange_authorization_code(CLIENT, loaded))
    assert run(provider.load_authorization_code(CLIENT, code)) is None
    with pytest.raises(TokenError):
        run(provider.exchange_authorization_code(CLIENT, loaded))


def test_login_link_works_once_and_expires(setup):
    provider, _, uid, clock = setup
    url = run(provider.authorize(CLIENT, PARAMS))
    request_id = parse_qs(urlparse(url).query)["request"][0]
    provider.complete_login(request_id, uid)
    with pytest.raises(LoginExpired):
        provider.complete_login(request_id, uid)

    url = run(provider.authorize(CLIENT, PARAMS))
    request_id = parse_qs(urlparse(url).query)["request"][0]
    clock.t += 11 * 60
    with pytest.raises(LoginExpired):
        provider.login_request(request_id)


def test_access_token_identifies_the_user_until_it_expires(setup):
    provider, _, uid, clock = setup
    tokens = tokens_for(provider, uid)
    assert tokens.expires_in == ACCESS_TTL_S
    access = run(provider.load_access_token(tokens.access_token))
    assert access.subject == str(uid) and access.scopes == ["garmin"]
    clock.t += ACCESS_TTL_S + 1
    assert run(provider.load_access_token(tokens.access_token)) is None


def test_tokens_are_stored_only_as_hashes(setup):
    provider, factory, uid, _ = setup
    tokens = tokens_for(provider, uid)
    with factory() as orm:
        dump = " ".join(str(v) for row in orm.execute(text("SELECT * FROM auth_tokens")) for v in row)
    assert tokens.access_token not in dump and tokens.refresh_token not in dump


def test_refresh_rotates_and_old_tokens_stop_working(setup):
    provider, _, uid, _ = setup
    first = tokens_for(provider, uid)
    old_refresh = run(provider.load_refresh_token(CLIENT, first.refresh_token))
    second = run(provider.exchange_refresh_token(CLIENT, old_refresh, ["garmin"]))
    assert run(provider.load_access_token(second.access_token)).subject == str(uid)
    assert run(provider.load_refresh_token(CLIENT, first.refresh_token)) is None
    assert run(provider.load_access_token(first.access_token)) is None
    with pytest.raises(TokenError):
        run(provider.exchange_refresh_token(CLIENT, old_refresh, ["garmin"]))


def test_refresh_token_expires(setup):
    provider, _, uid, clock = setup
    tokens = tokens_for(provider, uid)
    clock.t += REFRESH_TTL_S + 1
    assert run(provider.load_refresh_token(CLIENT, tokens.refresh_token)) is None


def test_revoking_removes_both_tokens_of_the_grant(setup):
    provider, _, uid, _ = setup
    tokens = tokens_for(provider, uid)
    run(provider.revoke_token(run(provider.load_access_token(tokens.access_token))))
    assert run(provider.load_access_token(tokens.access_token)) is None
    assert run(provider.load_refresh_token(CLIENT, tokens.refresh_token)) is None


def test_without_a_token_auth_mode_refuses_instead_of_using_local_data(setup):
    _, factory, _, _ = setup
    users.require_auth(True)
    try:
        with pytest.raises(PermissionError):
            users.current_user_id(factory)
    finally:
        users.require_auth(False)
    assert users.current_user_id(factory)  # stdio: the local user


def test_starting_a_login_clears_expired_rows(setup):
    provider, factory, uid, clock = setup
    tokens_for(provider, uid)
    login(provider, uid)  # a code never exchanged
    clock.t += REFRESH_TTL_S + 1
    run(provider.authorize(CLIENT, PARAMS))
    with factory() as orm:
        counts = [orm.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
                  for t in ("auth_tokens", "oauth_codes", "oauth_requests")]
    assert counts == [0, 0, 1]  # only the login just started
