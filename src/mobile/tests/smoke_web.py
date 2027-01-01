"""Exercise first-message recovery and project order with a simulated Mac.

Run with uv run --with playwright python src/mobile/tests/smoke_web.py
Requires local Chrome. All traffic is intercepted, including event streams.
"""
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

WEB = Path(__file__).resolve().parents[1] / "righty_mobile" / "web"
MOCK = """
window.streams = [];
window.writes = [];
window.reads = [];
window.behavior = "stalled";
const projects = ["Alpha", "Beta", "Zeta"].map((name, order) =>
    ({id:name, name, group:name, order}));
const threads = [["old",0,100,"live"],["new",2,300,"history"],["recent",0,200,"history"]]
    .map(([id,index,updatedAt,mode])=>({id,title:id,updatedAt,mode,project:projects[index]}));
window.fetch = async (path, options={}) => {
    const reply = (data, status=200) => new Response(JSON.stringify(data), {status});
    if (path === "/api/auth/me") return reply({device:{name:"tester"},csrfToken:"qa"});
    if (path === "/api/bots") return reply({bots:[]});
    if (path === "/api/threads?view=projects") return reply({threads,projects,codexConnected:true});
    if (path === "/api/threads" && options.method === "POST") {
        writes.push(JSON.parse(options.body));
        if (behavior === "offline") return reply({message:"服务未连接", committed:false},503);
        if (behavior === "reject") return reply({message:"项目未授权"},403);
        if (behavior === "drop") throw new TypeError("lost");
        if (behavior === "ok") return reply({threadId:"new"});
        return new Promise(()=>{});
    }
    if (path.startsWith("/api/creations?")) {
        reads.push(new URL(path,location.href).searchParams.get("messageId"));
        if (behavior === "unknown") return reply({status:"unknown"});
        return reply({status:"accepted",threadId:"new"});
    }
    throw Error("unexpected API");
};
window.EventSource = class extends EventTarget {
    constructor(path) {
        super();
        streams.push(this);
        const thread=threads.find(t=>t.id===path.split("/")[3]);
        const data=JSON.stringify({thread,mode:"live",codexConnected:true,approvals:[],queue:[],
            turns:[{id:"t",items:[{id:"u",type:"userMessage",text:writes.at(-1)?.text||"test"}]}]});
        setTimeout(()=>this.dispatchEvent(new MessageEvent("snapshot",{data})),100);
    }
    close() {}
};
"""


def run(browser):
    page = browser.new_page(viewport={"width": 375, "height": 780}, is_mobile=True, has_touch=True)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def local(route):
        name = urlparse(route.request.url).path.lstrip("/") or "index.html"
        if name not in {file.name for file in WEB.iterdir()}:
            return route.abort()
        route.fulfill(path=WEB / name)

    page.route("**/*", local)
    page.add_init_script(MOCK)
    page.set_default_timeout(6000)
    page.goto("https://righty.test/")
    page.wait_for_selector(".project-title")
    assert page.locator(".project-title").all_text_contents() == ["Zeta", "Alpha"]
    assert page.locator(".thread-card-title").all_text_contents() == ["new", "recent", "old"]
    page.click("#btn-new-thread")
    assert page.locator(".project-choice span").all_text_contents() == ["Zeta", "Alpha", "Beta"]
    page.locator(".project-choice").first.click()

    def send(behavior):
        page.evaluate("mode => window.behavior = mode", behavior)
        page.fill("#composer-input", "请检查表格")
        page.click("#send")

    send("reject")
    page.wait_for_selector("#send:enabled")
    assert page.input_value("#composer-input") == "请检查表格"
    assert page.is_hidden("#first-message")
    send("stalled")
    assert page.inner_text("#first-message") == "请检查表格"
    assert page.input_value("#composer-input") == ""
    assert page.inner_text("#upload-status")
    page.wait_for_selector("#timeline-items .msg-row")
    assert page.evaluate("writes.length===2 && reads.length===1 && reads[0]===writes[1].clientUserMessageId")
    assert page.locator(".msg-row.user:visible").count() == 1

    page.click("#btn-back-threads")
    page.locator(".project-new").first.click()
    send("drop")
    page.wait_for_selector("#timeline-items .msg-row")
    assert page.evaluate("writes.length===3 && reads.at(-1)===writes.at(-1).clientUserMessageId")
    page.click("#btn-back-threads")
    page.locator(".project-new").first.click()
    page.clock.install()
    send("unknown")
    page.clock.fast_forward(26000)
    page.wait_for_selector('#send[data-mode="check"]:enabled')
    assert page.input_value("#composer-input") == "请检查表格"
    page.evaluate("behavior='ok'")
    page.click("#send")
    page.wait_for_selector("#timeline-items .msg-row")
    assert page.evaluate("writes.length===4 && reads.at(-1)===writes.at(-1).clientUserMessageId")
    page.evaluate("""() => {
        const data = JSON.stringify({turnId:"t",itemId:"x",delta:"old stream"});
        streams[0].dispatchEvent(new MessageEvent("agent_delta",{data}));
        streams[0].dispatchEvent(new MessageEvent("auth_revoked"));
    }""")
    page.wait_for_timeout(100)
    assert page.is_visible("#view-thread")
    assert "old stream" not in page.inner_text("#timeline-items")
    page.click("#btn-back-threads")
    page.locator(".project-new").first.click()
    send("offline")
    page.wait_for_selector("#send:enabled")
    assert page.input_value("#composer-input") == "请检查表格"
    assert page.inner_text("#toast") == "服务未连接"
    send("unknown")
    page.clock.fast_forward(26000)
    page.wait_for_selector("#resume-draft")
    assert not page.is_editable("#composer-input")
    page.click("#resume-draft")
    assert page.is_editable("#composer-input")
    page.evaluate("behavior='ok'")
    page.click("#send")
    page.wait_for_selector("#timeline-items .msg-row")
    assert page.evaluate("writes.length===7 && writes[5].clientUserMessageId===writes[6].clientUserMessageId")
    assert not errors, errors
    print("Recent projects, draft restoration, stalled and lost responses, timeout and read-only checks passed")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        run(playwright.chromium.launch(channel=None if os.getenv("GITHUB_ACTIONS") else "chrome", headless=True))
