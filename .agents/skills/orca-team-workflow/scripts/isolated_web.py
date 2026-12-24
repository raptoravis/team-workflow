"""Playwright cases for the disposable DokiWorlds checkout only."""

from __future__ import annotations

from pathlib import Path

GUEST = "guest-home-launch.spec.ts"
ACCOUNT = "account-checkout-return.spec.ts"
HOME = "home-journey-save.spec.ts"
LANDING = "lp-first-click.spec.ts"
CASES: dict[str, dict[str, list[str]]] = {
    "billing": {ACCOUNT: ["account checkout waits for its own posted order across reloads"]},
    "campaign": {
        LANDING: [
            "accepts the first click before hydration (en)",
            "accepts the first click before hydration (zh-TW)",
        ],
        GUEST: [
            "MTW call locale handoff retains campaign through email login",
            "complete PostHog bodies omit sensitive campaign values on landing and SDK capture",
            "guest dismiss, banner and die clicks have distinct attribution",
            "guest World filters the carousel and directory, then hands the current story to the signed-in slot",
        ],
    },
    "journey": {HOME: ["MTW offered quest switches to an active goal and survives refresh"]},
    "transfer": {
        GUEST: [
            "expired trial shows standard copy and handles a full account gracefully",
            "a stalled guest transfer unlocks and survives refresh without starting a new game",
        ]
    },
}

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

HANDOFF = r"""
test('MTW call locale handoff retains campaign through email login', async ({page}) => {
  test.setTimeout(160000)
  const fixture = await mockLaunch(page, {packId:'three_heirs_en'})
  await page.route('**/api/lp/three-heirs/reply', route => {
    const body = route.request().postDataJSON()
    expect(body.locale).toBe('en')
    return route.fulfill({contentType:'text/event-stream',body:'data: {"delta":"reply '+body.history.length+'"}\n\ndata: {"done":true}\n\n'})
  })
  const campaign = '/lp/three-heirs?utm_source=mtw&gclid=fixture&lang='
  await page.goto(campaign + 'zh-TW')
  await expect(page.getByRole('button', {name:'接聽'})).toBeVisible()
  await page.goto(campaign + 'en')
  await page.getByRole('button', {name:'Accept Call'}).click()
  await expect(page.getByRole('log')).toBeVisible()
  for (let index=0; index<3; index++) {
    await page.locator('#call-reply').fill('QA '+index)
    await page.locator('#call-reply').press('Enter')
    await expect(page.getByRole('log')).toContainText('reply '+index)
  }
  const story = page.locator('dialog[open] a[href^="/scripts/three_heirs_en"]').first()
  await expect(story).toBeVisible()
  const url = new URL((await story.getAttribute('href'))!,page.url())
  expect(Object.fromEntries(url.searchParams)).toMatchObject({lang:'en',from_lp:'three-heirs',utm_source:'mtw',gclid:'fixture'})
  await story.click()
  await expect(page).toHaveURL(/\/scripts\/three_heirs_en\?/)
  await settleOpening(page)
  await page.getByRole('button', {name:'Sign in to save your story'}).click()
  await signIn(page)
  await expect(page).toHaveURL(/\/scripts\/three_heirs_en\?.*saveSlot=2.*resume=1/)
  await expect.poll(() => fixture.requests.some(r => r.signedIn && r.slot === '2')).toBe(true)
  await fixture.check('lp_accepted', {locale:'en'})
  await fixture.check('lp_story_clicked', {locale:'en'})
  expect(fixture.captured.some(e => e.properties.utm_source === 'mtw')).toBe(true)
  expect(fixture.unreadable).toEqual([])
})
"""

JOURNEY = r"""
test('MTW offered quest switches to an active goal and survives refresh', async ({page, baseURL}, info) => {
  await page.context().addCookies([{name:'NEXT_LOCALE', value:'zh-TW', url:baseURL!}])
  const user = {id:'journey-player', display_name:'QA', permissions:[]}
  const avatar = {id:'avatar', displayName:'QA', level:1, xp:0, nextLevelXp:50}
  const offered = {title:'寻回灯塔机芯', detail:'到修灯站询问'}
  const active = {title:'查明停灯真相', detail:'在档案馆调查'}
  let accepted = false
  await page.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname
    const json = (value: unknown) => route.fulfill({json:value})
    if (path === '/api/auth/me') return json(user)
    if (path === '/api/home') return json({avatarCount:1,defaultAvatarId:'avatar',player:avatar,avatars:[avatar],tasks:[],stats:{worldsPlayed:1}})
    if (path === '/api/home/character-access') return json({avatarCount:1})
    if (path === '/api/game/slots') return json({quota:null, slots:[{
      packId:'quota_harbor', packTitle:'Harbor QA', roomName:'Harbor', slot:1, status:'ready',
      savedAt:'2026-11-20T12:00:00Z', isCurrentJourney:true,
      currentObjective:accepted ? active.title : null,
      currentObjectiveDetail:accepted ? active.detail : null,
      offeredObjective:accepted ? null : offered, activeObjectives:accepted ? {quest_1:active} : {},
      defaultTrackedQuest:accepted ? 'quest_1' : null
    }]})
    if (path === '/api/home/interests') return json({audience:'all',genres:[],tags:[]})
    if (path === '/api/home/recommendations') return json({surface:'home',matchCount:0,items:[]})
    if (path === '/api/plaza') return json({market:[],concepts:[]})
    if (path === '/api/worlds/catalog') return json({worlds:[]})
    if (path === '/api/game/packs') return json([])
    return json({})
  })
  await mockAccount(page,user)
  await page.goto('/home')
  const card = page.getByTestId('home-journey')
  await expect(card.getByText(zh.hub.homeJourneyOffered, {exact:true})).toBeVisible()
  await expect(card.getByText(offered.title,{exact:true})).toBeVisible()
  await expect(card).not.toContainText(zh.hub.homeJourneyGoal)
  await card.screenshot({path:info.outputPath('offered.png')})
  accepted = true
  await page.reload()
  await expect(card.getByText(zh.hub.homeJourneyGoal,{exact:true})).toBeVisible()
  await expect(card.getByText(active.title,{exact:true})).toBeVisible()
  await expect(card).not.toContainText(offered.title)
  await expect(card).not.toContainText(zh.hub.homeJourneyOffered)
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await card.screenshot({path:info.outputPath('active.png')})
})
"""


def prepare(frontend: Path) -> None:
    tests = frontend / "tests/e2e"
    for name in (GUEST, ACCOUNT, HOME, LANDING):
        original = (tests / name).read_text(encoding="utf-8")
        if name == ACCOUNT:
            for needle in ("/orders?checkout_session_id=", "    reads++", "  await seedSignedInSession(page)"):
                if needle not in original:
                    raise ValueError(f"Unexpected {ACCOUNT} template structure: missing {needle!r}")
            original = original.replace("/orders?checkout_session_id=", "/orders/reconcile?checkout_session_id=")
            original = original.replace("正在核对本笔订单", "支付完成，正在同步到賬").replace("钻石已到账", "鑽石已到賬")
            original = original.replace("toHaveText('60')", "toHaveText('60鑽')")
            original = original.replace("    reads++", "    expect(route.request().method()).toBe('POST')\n    reads++")
            original = original.replace(
                "  await seedSignedInSession(page)",
                """  await seedSignedInSession(page)
  await page.route('**/api/auth/tokens', r => r.fulfill({json:{tokens:[]}}))
  await page.route('**/api/public-runtime-config.js', r => r.fulfill({contentType:'application/javascript', body:'window.__DOKI_PUBLIC_CONFIG__ = {cdnBaseUrl: location.origin}'}))""",
            )
            original = original.replace(
                "diamonds: 60, status:",
                "diamonds: 60, grants: paid ? [{itemId:'diamond',quantity:60,delivered:true}] : [], status:",
            )
        if name == GUEST:
            original += HANDOFF
            original = original.replace(
                "if (await skip.isVisible()) await skip.click()",
                "if (await skip.isVisible()) await skip.press('Enter')",
            )
        if name == HOME:
            if "test('journey follows" not in original:
                raise ValueError(f"Unexpected {HOME} template structure")
            original = original[: original.index("test('journey follows")] + JOURNEY
        if name == LANDING:
            original = original.replace("route.abort()", "route.abort('blockedbyclient')")
        (tests / ("mtw-" + name)).write_text(GUARD + original, encoding="utf-8")


def landing_server(backend: Path):
    """Provide only the public LP fields to the Next server, with no AI calls or external proxy."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    payload = json.loads((backend / "app/lp/three-heirs.json").read_text(encoding="utf-8"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            lang = parse_qs(url.query).get("locale", ["en"])[0]
            if url.path != "/api/lp/three-heirs" or lang not in ("zh-TW", "en"):
                self.send_error(404)
                return
            call = {**payload, **payload["locales"][lang]}
            data = {
                name: call[name]
                for name in (
                    "slug",
                    "target_pack_id",
                    "title",
                    "caller",
                    "identity",
                    "opening",
                    "suggestions",
                    "max_turns",
                    "settlement",
                )
            }
            data.update(locale=lang, portrait="/favicon.svg", scene="/favicon.svg", portrait_video=None)
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)
