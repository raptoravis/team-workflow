"""Playwright cases for the disposable DokiWorlds checkout only."""
from pathlib import Path
import json
import re

import qa_sources
import qa_matrix

GUEST = "guest-home-launch.spec.ts"
ACCOUNT = "account-checkout-return.spec.ts"
HOME = "home-journey-save.spec.ts"
LANDING = "lp-first-click.spec.ts"
ENCOUNTER = "encounter.spec.ts"
TOUCH = "encounter-touch.spec.ts"
CASES = {
    "encounter": {ENCOUNTER: ["MTW compact encounter desktop"], TOUCH: ["MTW compact encounter touch"]},
    "billing": {ACCOUNT: ["account checkout waits for its own posted order across reloads"]},
    "campaign": {LANDING: ["accepts the first click before hydration (en)", "accepts the first click before hydration (zh-TW)"],
                 GUEST: ["MTW call locale handoff retains campaign through email login",
                         "complete PostHog bodies omit sensitive campaign values on landing and SDK capture",
                         "guest dismiss, banner and die clicks have distinct attribution",
                         "guest World filters the carousel and directory, then hands the current story to the signed-in slot"]},
    "journey": {HOME: ["MTW offered quest switches to an active goal and survives refresh"]},
    "transfer": {GUEST: ["expired trial shows standard copy and handles a full account gracefully",
                         "a stalled guest transfer unlocks and survives refresh without starting a new game"]},
}

# Page-level fixture routes (including the local PostHog collector) run before
# the context guard. Nothing else may reach a remote service.
GUARD = r"""
test.beforeEach(async ({ context, baseURL, page }) => {
  if (!baseURL || new URL(baseURL).hostname !== '127.0.0.1') throw Error('Local sandbox required')
  await context.route('**/*', route => {
    const url = new URL(route.request().url())
    return url.origin === baseURL ? route.continue() : route.abort('blockedbyclient')
  })
  const errors: string[] = []
  page.on('pageerror', err => { errors.push('pageerror'); console.log('MTW_PAGE',err.name,err.message.slice(0,130)) })
  page.on('console', m => {
    if (m.type() !== 'error') return
    if (m.text().includes('net::ERR_BLOCKED_BY_CLIENT')) errors.push('external-block')
    else if (m.text().includes('status of 403')) errors.push('injected-403-console')
    else {errors.push('console');console.log('MTW_CONSOLE',m.text().slice(0,130))}
  })
  await page.route(/\/assets\/(?:cover|character_6|scene_[1-5])\.png$/, route =>
    route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><rect width="40" height="40" fill="#449"/></svg>'}))
  page.on('response', r => {
    if (r.status() >= 400) errors.push(r.status() === 403 && new URL(r.url()).pathname === '/api/director/turn/stream' ? 'injected-403' : 'http-' + r.status())
  })
  ;(page as any).__mtwErrors = errors
})
test.afterEach(async ({ page }, info) => {
  const errors = (page as any).__mtwErrors as string[]
  if (page.url().startsWith('http://127.0.0.1:')) {
    await page.screenshot({path: info.outputPath('final.png'), timeout: 10000})
  }
  console.log('MTW_EVENTS', JSON.stringify(errors))
  const fault = info.title.startsWith('expired trial shows standard copy')
  const unexpected = errors.filter(x => x !== 'external-block' && !(fault && x.startsWith('injected-403')))
  expect(unexpected).toEqual([])
  if (fault) expect(errors.filter(x => x === 'injected-403')).toHaveLength(1)
})
"""


def prepare_encounter(frontend: Path):
    """Supply the missing story context in the disposable preview, never change game components."""
    preview = frontend / "src/app/v3-orthogonal-preview/Preview.tsx"
    source = preview.read_text(encoding="utf8")
    start = "function PreviewBody() {"
    shell = "<GameShell controller={controller} />"
    anchor = "const switchTab = "
    if any(source.count(text) != 1 for text in (start, shell, anchor)):
        raise ValueError("Unexpected encounter preview structure")
    source = source.replace(start, "import { StoryHookContext, useStoryHookState } from "
                            "'@/free-roam/ui/extensions/guidance/StoryHook'\n" + start)
    source = source.replace(anchor, "const hook = useStoryHookState(registry.pack, "
                            "(state.activeEncounter?.roundIndex ?? 0) + 1, 'mtw-preview', 'fixture')\n  " + anchor)
    preview.write_text(source.replace(shell, "<StoryHookContext.Provider value={hook}>" + shell +
                                      "</StoryHookContext.Provider>"), encoding="utf8")
    execution = qa_matrix.current.get()
    roles = execution.get("browser_files", {})
    tests = frontend / execution.get("browser_root", "tests/e2e")
    helpers, sep, _ = (tests / roles.get("home", HOME)).read_text(encoding="utf8").partition("test('journey follows")
    if not sep or "function mockAccount(" not in helpers:
        raise ValueError("Missing isolated account fixture")
    for name in (roles.get("encounter", ENCOUNTER), roles.get("touch", TOUCH)):
        mode = "const touch = " + ("true" if name == roles.get("touch", TOUCH) else "false") + "\n"
        (tests / ("mtw-" + name)).write_text(GUARD + helpers + mode + qa_sources.text(frontend.parent, "encounter-test.ts"), encoding="utf8")


def validate_fixtures(data):
    try:
        if (not isinstance(data, dict) or not isinstance(data["routes"], dict)
                or not isinstance(data["journey"], dict)):
            raise ValueError
        expected = {"auth_me", "game_packs", "game_slots", "home", "home_character_access",
                    "home_interests", "home_recommendations", "plaza", "worlds_catalog"}
        if (data["routes"].keys() != expected or len(set(data["routes"].values())) != len(expected)
                or not all(re.fullmatch(r"/api/(?:[\w-]+/)*[\w-]+", p) for p in data["routes"].values())):
            raise ValueError
        for key in ("default", "encounter"):
            routes = data["warmup"][key]
            if (not isinstance(routes, list) or not 1 <= len(routes) <= 16
                    or not all(re.fullmatch(r"/(?:[\w-]+/)*[\w-]*(?:\?lang=[\w-]+)?", r) for r in routes)):
                raise ValueError
        landing = data["landing"]
        if (not re.fullmatch(r"/api/lp/[\w-]+", landing["endpoint"])
                or not re.fullmatch(r"app/lp/[\w-]+\.json", landing["payload"])
                or sorted(landing["languages"]) != ["en", "zh-TW"]
                or sorted(data["languages"]) != ["en", "zh-CN", "zh-TW"]):
            raise ValueError
        journey = data["journey"]
        values = [journey[k] for k in ("player", "avatar", "pack")]
        for step in ("offered", "active"):
            values.extend(journey[step][key] for key in ("title", "detail"))
        if not all(isinstance(v, str) and v.isprintable() and 1 <= len(v) <= 200 for v in values):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid QA fixture data") from exc


def journey_script(fixtures, template):
    if fixtures is None:
        return template
    journey = fixtures["journey"]
    # Substitute JSON literals in one pass. No fixture value is executable source.
    literals = {"journey-player": journey["player"], "avatar": journey["avatar"], "quota_harbor": journey["pack"],
                "寻回灯塔机芯": journey["offered"]["title"], "到修灯站询问": journey["offered"]["detail"],
                "查明停灯真相": journey["active"]["title"], "在档案馆调查": journey["active"]["detail"]}
    for path in re.findall(r"'(/api/[\w/-]+)'", template):
        literals[path] = fixtures["routes"][path[5:].replace("/", "_").replace("-", "_")]
    return re.sub(r"'([^'\n]*)'", lambda m: json.dumps(literals[m[1]]) if m[1] in literals else m[0], template)


def prepare(frontend: Path, *, fixtures=None):
    execution = qa_matrix.current.get()
    roles = execution.get("browser_files", {})
    tests = frontend / execution.get("browser_root", "tests/e2e")
    for role, default in (("guest", GUEST), ("account", ACCOUNT), ("home", HOME), ("landing", LANDING)):
        name = roles.get(role, default)
        original = (tests / name).read_text(encoding="utf8")
        if role == "account":
            for needle in ("/orders?checkout_session_id=", "    reads++", "  await seedSignedInSession(page)"):
                if needle not in original:
                    raise ValueError(f"Unexpected {ACCOUNT} template structure: missing {needle!r}")
            # The deployed reconciliation endpoint is a POST, not the retired GET.
            original = original.replace("/orders?checkout_session_id=", "/orders/reconcile?checkout_session_id=")
            original = original.replace("正在核对本笔订单", "支付完成，正在同步到賬").replace("钻石已到账", "鑽石已到賬")
            original = original.replace("toHaveText('60')", "toHaveText('60鑽')")
            original = original.replace("    reads++", "    expect(route.request().method()).toBe('POST')\n    reads++")
            original = original.replace("  await seedSignedInSession(page)", """  await seedSignedInSession(page)
  await page.route('**/api/auth/tokens', r => r.fulfill({json:{tokens:[]}}))
  await page.route('**/api/public-runtime-config.js', r => r.fulfill({contentType:'application/javascript', body:'window.__DOKI_PUBLIC_CONFIG__ = {cdnBaseUrl: location.origin}'}))""")
            original = original.replace("diamonds: 60, status:", "diamonds: 60, grants: paid ? [{itemId:'diamond',quantity:60,delivered:true}] : [], status:")
        if role == "guest":
            original += qa_sources.text(frontend.parent, "handoff.ts")
            original = original.replace("if (await skip.isVisible()) await skip.click()",
                                        "if (await skip.isVisible()) await skip.press('Enter')")
        if role == "home":
            if "test('journey follows" not in original:
                raise ValueError(f"Unexpected {HOME} template structure")
            original = original[:original.index("test('journey follows")] + journey_script(fixtures, qa_sources.text(frontend.parent, "journey.ts"))
        if role == "landing":
            original = original.replace("route.abort()", "route.abort('blockedbyclient')")
        (tests / ("mtw-" + name)).write_text(GUARD + original, encoding="utf8")


def landing_server(backend, *, fixtures=None):
    """Provide only the public LP fields to the Next server, no AI calls or network proxy."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit, parse_qs

    landing = fixtures["landing"] if fixtures else dict(payload="app/lp/three-heirs.json",
                                                       endpoint="/api/lp/three-heirs", languages=("zh-TW", "en"))
    payload = json.loads((backend / landing["payload"]).read_text(encoding="utf8"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            lang = parse_qs(url.query).get("locale", ["en"])[0]
            if url.path != landing["endpoint"] or lang not in landing["languages"]:
                self.send_error(404)
                return
            call = {**payload, **payload["locales"][lang]}
            data = {name: call[name] for name in (
                "slug", "target_pack_id", "title", "caller", "identity", "opening",
                "suggestions", "max_turns", "settlement")}
            data.update(locale=lang, portrait="/favicon.svg", scene="/favicon.svg", portrait_video=None)
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)
