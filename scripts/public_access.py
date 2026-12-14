#!/usr/bin/env python3
"""Make the site reachable from outside Tailscale through a Cloudflare Tunnel, gated by Cloudflare Access.

  scripts/public_access.py check   what is configured and what is missing (changes nothing)
  scripts/public_access.py on      create/refresh the Access gate and the tunnel, then point DNS at the tunnel
  scripts/public_access.py off     point DNS back at the Tailscale address (the tunnel and gate are kept, unused)

Reads from the env file (never prints secret values):
  CLOUDFLARE_ACCESS_API_TOKEN  token with Account > Cloudflare Tunnel: Edit, Account > Access: Apps and Policies: Edit,
                               Account > Access: Organizations, Identity Providers, and Groups: Edit,
                               Zone > DNS: Edit (somuchflare.com)
  PUBLIC_ACCESS_EMAILS         who may pass the gate: comma-separated addresses and/or @domains
  SITE_HOST, TAILSCALE_IP      as already used by scripts/prod.sh
Writes PUBLIC_TUNNEL_TOKEN and PUBLIC_MEDIA_HOST to the env file; scripts/prod.sh starts the tunnel when both are set.

Order matters: the gate is created and verified BEFORE DNS is changed, and cloudflared itself refuses any request for
the application that does not carry a valid Access token, so the app is never reachable without the gate.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENVF = Path(os.environ.get("DAS_ENV_FILE") or ROOT / ".env")
API = "https://api.cloudflare.com/client/v4"
SITE_PORT, MEDIA_PORT = 47080, 47090
APP_NAME, TUNNEL_NAME = "Annotation Suite", "annotation-suite"


def envget(key, default=""):
    val = default
    for line in ENVF.read_text().splitlines():
        if line.startswith(key + "="):
            val = line[len(key) + 1:].strip().strip("\"'")
    return val


def envset(key, value):
    lines = [ln for ln in ENVF.read_text().splitlines() if not ln.startswith(key + "=")]
    lines.append(f"{key}={value}")
    tmp = ENVF.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(ENVF)


TOKEN = envget("CLOUDFLARE_ACCESS_API_TOKEN")


class CfError(Exception):
    pass


def cf(method, path, body=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            data = json.load(e)
        except Exception:
            data = {"errors": [{"message": f"HTTP {e.code}"}]}
    if not data.get("success"):
        raise CfError(f"{method} {path.split('?')[0]}: " + "; ".join(str(x.get("message")) for x in data.get("errors") or [{}]))
    return data["result"]


def context():
    site = envget("SITE_HOST")
    zone_name = ".".join(site.split(".")[-2:])
    zones = cf("GET", f"/zones?name={zone_name}")
    if not zones:
        raise CfError(f"the token cannot see the zone {zone_name}")
    label = site.split(".")[0]
    return {"site": site, "media": f"{label}-media.{zone_name}", "zone": zones[0]["id"], "account": zones[0]["account"]["id"]}


def allowed():
    out = []
    for item in [x.strip().lower() for x in envget("PUBLIC_ACCESS_EMAILS").split(",") if x.strip()]:
        out.append({"email_domain": {"domain": item[1:]}} if item.startswith("@") else {"email": {"email": item}})
    return out


def team(ctx):
    org = cf("GET", f"/accounts/{ctx['account']}/access/organizations")
    return org["auth_domain"].split(".")[0]


def ensure_login_method(ctx):
    """Visitors prove their address with a one-time code by email; without a login method nobody can pass the gate."""
    a = ctx["account"]
    idps = cf("GET", f"/accounts/{a}/access/identity_providers")
    if not any(x.get("type") == "onetimepin" for x in idps):
        cf("POST", f"/accounts/{a}/access/identity_providers", {"name": "One-time PIN", "type": "onetimepin", "config": {}})


def ensure_gate(ctx):
    a = ctx["account"]
    ensure_login_method(ctx)
    apps = [x for x in cf("GET", f"/accounts/{a}/access/apps") if x.get("domain") == ctx["site"]]
    spec = {"name": APP_NAME, "domain": ctx["site"], "type": "self_hosted", "session_duration": "24h",
            "app_launcher_visible": False}
    app = cf("PUT", f"/accounts/{a}/access/apps/{apps[0]['id']}", spec) if apps else cf("POST", f"/accounts/{a}/access/apps", spec)
    pol = {"name": "Invited people", "decision": "allow", "include": allowed()}
    existing = cf("GET", f"/accounts/{a}/access/apps/{app['id']}/policies")
    if existing:
        cf("PUT", f"/accounts/{a}/access/apps/{app['id']}/policies/{existing[0]['id']}", pol)
        for extra in existing[1:]:
            cf("DELETE", f"/accounts/{a}/access/apps/{app['id']}/policies/{extra['id']}")
    else:
        cf("POST", f"/accounts/{a}/access/apps/{app['id']}/policies", pol)
    return app["aud"]


def ensure_tunnel(ctx, team_name, aud):
    a = ctx["account"]
    found = [t for t in cf("GET", f"/accounts/{a}/cfd_tunnel?is_deleted=false&name={TUNNEL_NAME}")]
    tid = found[0]["id"] if found else cf("POST", f"/accounts/{a}/cfd_tunnel", {"name": TUNNEL_NAME, "config_src": "cloudflare"})["id"]
    cf("PUT", f"/accounts/{a}/cfd_tunnel/{tid}/configurations", {"config": {"ingress": [
        {"hostname": ctx["site"], "service": f"http://127.0.0.1:{SITE_PORT}",
         "originRequest": {"access": {"required": True, "teamName": team_name, "audTag": [aud]}}},
        {"hostname": ctx["media"], "service": f"http://127.0.0.1:{MEDIA_PORT}"},
        {"service": "http_status:404"},
    ]}})
    envset("PUBLIC_TUNNEL_TOKEN", cf("GET", f"/accounts/{a}/cfd_tunnel/{tid}/token"))
    envset("PUBLIC_MEDIA_HOST", ctx["media"])
    return tid


def tunnel_connected(ctx, tid):
    return bool(cf("GET", f"/accounts/{ctx['account']}/cfd_tunnel/{tid}").get("connections"))


def set_dns(ctx, name, rtype, content, proxied):
    z = ctx["zone"]
    recs = cf("GET", f"/zones/{z}/dns_records?name={name}")
    body = {"type": rtype, "name": name, "content": content, "proxied": proxied, "ttl": 1}
    if recs:
        cf("PUT", f"/zones/{z}/dns_records/{recs[0]['id']}", body)
        for extra in recs[1:]:
            cf("DELETE", f"/zones/{z}/dns_records/{extra['id']}")
    else:
        cf("POST", f"/zones/{z}/dns_records", body)


def probe(url):
    """Status and redirect target of an anonymous request, without following redirects."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(url, timeout=20) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", "")
    except Exception as e:  # DNS not yet propagated, etc.
        return 0, str(e)


def check():
    ok = True
    def say(good, text):
        nonlocal ok
        ok = ok and good
        print(("ok      " if good else "MISSING ") + text)
    say(bool(TOKEN), "CLOUDFLARE_ACCESS_API_TOKEN is set in the env file")
    say(bool(allowed()), "PUBLIC_ACCESS_EMAILS lists at least one address or @domain")
    if not TOKEN:
        return False
    try:
        ctx = context()
        say(True, f"token can read the zone; hostnames will be {ctx['site']} (app) and {ctx['media']} (media)")
    except CfError as e:
        say(False, f"zone access ({e})")
        return False
    for label, fn in (("Zero Trust is enabled on the account and the token may read its settings", lambda: team(ctx)),
                      ("token may manage Access applications", lambda: cf("GET", f"/accounts/{ctx['account']}/access/apps")),
                      ("token may manage tunnels", lambda: cf("GET", f"/accounts/{ctx['account']}/cfd_tunnel?is_deleted=false")),
                      ("token may edit DNS", lambda: cf("GET", f"/zones/{ctx['zone']}/dns_records?name={ctx['site']}"))):
        try:
            fn()
            say(True, label)
        except CfError as e:
            say(False, f"{label} ({e})")
    return ok


def on():
    if not check():
        sys.exit("not ready: nothing was changed")
    ctx = context()
    team_name = team(ctx)
    aud = ensure_gate(ctx)
    print(f"gate ready: Cloudflare Access application for {ctx['site']} ({len(allowed())} allow rule(s))")
    tid = ensure_tunnel(ctx, team_name, aud)
    print("tunnel configured; starting it")
    subprocess.run([str(ROOT / "scripts/prod.sh"), "restart", "api", "worker", "minio", "caddy"], check=True)
    subprocess.run([str(ROOT / "scripts/prod.sh"), "up"], check=True)
    for _ in range(30):
        if tunnel_connected(ctx, tid):
            break
        time.sleep(2)
    else:
        sys.exit("the tunnel did not connect (see cloudflared.log); DNS was NOT changed")
    target = f"{tid}.cfargotunnel.com"
    set_dns(ctx, ctx["media"], "CNAME", target, True)
    set_dns(ctx, ctx["site"], "CNAME", target, True)
    print("DNS now points at the tunnel; checking the gate from the outside")
    for _ in range(30):
        code, loc = probe(f"https://{ctx['site']}/login")
        if code in (302, 303) and "cloudflareaccess.com" in loc:
            print(f"verified: an anonymous request to https://{ctx['site']} is sent to the Cloudflare Access sign-in")
            return
        if code == 200:
            off()
            sys.exit("an anonymous request reached the app without the gate: DNS was switched back to Tailscale")
        time.sleep(4)
    print(f"could not confirm the gate yet (last result {code}); DNS may still be propagating - run 'check' and retry")


def off():
    ctx = context()
    set_dns(ctx, ctx["site"], "A", envget("TAILSCALE_IP"), False)
    z = ctx["zone"]
    for rec in cf("GET", f"/zones/{z}/dns_records?name={ctx['media']}"):
        cf("DELETE", f"/zones/{z}/dns_records/{rec['id']}")
    lines = [ln for ln in ENVF.read_text().splitlines() if not ln.startswith(("PUBLIC_TUNNEL_TOKEN=", "PUBLIC_MEDIA_HOST="))]
    ENVF.write_text("\n".join(lines) + "\n")
    subprocess.run([str(ROOT / "scripts/prod.sh"), "restart", "cloudflared", "api", "worker", "minio", "caddy"], check=False)
    print(f"{ctx['site']} is reachable only over Tailscale again")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd == "check":
            sys.exit(0 if check() else 1)
        elif cmd == "on":
            on()
        elif cmd == "off":
            off()
        else:
            sys.exit(__doc__)
    except CfError as e:
        sys.exit(f"Cloudflare refused: {e}")
