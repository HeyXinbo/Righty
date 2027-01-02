// Render authorized projects on a separate HTTPS origin. Keep JPEG mode for local-only setups.
function createWebPreview({$, ui, icon, api, state, android, closeSheets}) {
  const panel = $("web-viewer"), screen = $("web-screen"), stage = $("web-stage");
  const notice = $("web-notice"), tools = $("web-tools"), entry = $("web-entry"), input = $("web-input");
  let current, pointer;
  $("web-close").innerHTML = icon("m15 5-7 7 7 7", 23);
  $("web-refresh").innerHTML = icon("M20 10a8 8 0 1 0 0 5M20 4v6h-6", 21);
  $("web-back").innerHTML = icon("M20 12H4m7-7-7 7 7 7", 20);
  $("web-keyboard").innerHTML = icon("M2 5h20v14H2zM6 9h.1M10 9h.1M14 9h.1M18 9h.1M6 12h.1M10 12h.1M14 12h.1M18 12h.1M9 15.5h6", 22);
  $("web-erase").innerHTML = icon("M9 5h13v14H9l-7-7zM12 9l6 6m0-6-6 6", 20);
  $("web-done").innerHTML = icon("m5 9 7 7 7-7", 20);

  function zoom(active) {
    stage.classList.toggle("web-zoomed", active);
    const btn = $("web-zoom");
    btn.setAttribute("aria-pressed", String(active));
    btn.setAttribute("aria-label", ui(active ? "适宽" : "放大"));
    btn.innerHTML = icon("M16 16l5 5M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M6 10h8" + (active ? "" : "M10 6v8"), 20);
    stage.scrollLeft = 0;
  }
  $("web-zoom").onclick = () => zoom(!stage.classList.contains("web-zoomed"));

  function send(view, body) {
    return api(view.api, {method:"POST", json:body});
  }
  function release(view) {
    clearNative(view);
    clearTimeout(view.timer);
    if (view.session) {
      send(view, {action:"close", session:view.session}).catch(() => {});
      view.session = null;
    }
    if (view.blob) URL.revokeObjectURL(view.blob);
  }
  function keyboard(show) {
    entry.classList.toggle("hidden", !show);
    tools.classList.toggle("hidden", show || !current?.session);
    if (show) input.focus();
    else { input.blur(); input.value = ""; }
  }
  function close(navigate = false) {
    if (!current) return;
    if (navigate && history.state?.webPreview) {
      // Drop child navigation entries before returning to the chat.
      current.frame?.remove();
      history.back();
      return;
    }
    const view = current;
    current = pointer = null;
    zoom(false);
    $("web-zoom").classList.add("hidden");
    release(view);
    keyboard(false);
    panel.classList.remove("web-loading");
    panel.classList.add("hidden");
    $("view-thread").removeAttribute("inert");
    screen.removeAttribute("src");
    screen.classList.add("hidden");
    notice.replaceChildren();
    $("web-url").textContent = "";
    if (view.focus?.isConnected) view.focus.focus({preventScroll:true});
  }
  function back() {
    if (!current) return false;
    if (!entry.classList.contains("hidden")) keyboard(false);
    else close(true);
    return true;
  }

  function size(view) {
    if (view.desktop) return {width:1280, height:860};
    const width = Math.max(320, Math.min(480, stage.clientWidth));
    return {width, height:Math.min(1050, Math.max(400, Math.round(width * stage.clientHeight / stage.clientWidth)))};
  }
  function button(label, run) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    btn.onclick = run;
    notice.append(btn);
    return btn;
  }
  function fail(view, message) {
    if (current !== view) return;
    release(view);
    view.failed = true;
    view.queue.length = 0;
    keyboard(false);
    panel.classList.remove("web-loading");
    screen.classList.add("hidden");
    screen.removeAttribute("src");
    notice.classList.remove("hidden");
    notice.textContent = message;
    button(ui("重试预览"), () => open(view.link, true));
    if (view.link) button(ui("查看项目服务"), () => open("", true));
  }

  function display(view, result) {
    if (result.image) {
      const bytes = Uint8Array.from(atob(result.image), c => c.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes], {type:"image/jpeg"}));
      screen.src = url;
      if (view.blob) URL.revokeObjectURL(view.blob);
      view.blob = url;
    }
    view.width = result.width;
    view.tag = result.tag;
    notice.classList.add("hidden");
    screen.classList.remove("hidden");
    $("web-url").textContent = "localhost:" + view.site.port + result.path;
    $("web-title").textContent = ui("网页预览") + " · " + result.width + " × " + result.height;
    $("web-zoom").classList.toggle("hidden", !view.desktop);
    $("web-desktop").setAttribute("aria-pressed", String(view.desktop));
    $("web-phone").setAttribute("aria-pressed", String(!view.desktop));
  }

  // Only one request in flight. User input takes precedence over the next frame.
  async function pump(view) {
    if (view !== current || view.busy || view.failed || !view.site) return;
    clearTimeout(view.timer);
    if (!view.queue.length && document.hidden) return;
    const op = view.queue.shift() || {action:"frame"};
    view.busy = true;
    if (op.action !== "frame") panel.classList.add("web-loading");
    try {
      const result = await send(view, {session:view.session, tag:view.tag, ...op});
      if (view !== current) {
        if (op.action === "open") release({...view, session:result.session});
        return;
      }
      view.session = result.session;
      display(view, result);
      view.delay = op.action !== "frame" ? 250 : result.image ? 650 : Math.min(2200, view.delay + 400);
    } catch (err) {
      fail(view, err.data?.message || ui("网页预览中断，请检查开发服务"));
    } finally {
      view.busy = false;
      if (current === view && !view.failed) {
        panel.classList.remove("web-loading");
        view.timer = setTimeout(() => pump(view), view.queue.length ? 0 : view.delay);
      }
    }
  }
  function action(op) {
    const view = current;
    if (!view?.site || view.failed || view.queue.length >= 12) return;
    const last = view.queue.at(-1);
    if (op.action === "scroll" && last?.action === "scroll") {
      for (const key of ["dx","dy"]) last[key] = Math.max(-2, Math.min(2, last[key] + op[key]));
    } else view.queue.push(op);
    pump(view);
  }
  function clearNative(view) {
    clearTimeout(view.startup);
    clearTimeout(view.renew);
    view.frame?.remove();
    view.frame = null;
    $("web-native").classList.add("hidden");
    $("web-external").removeAttribute("href");
    if (view.lease && !view.external) {
      send(view, {action:"release", session:view.lease}).catch(() => {});
    }
    view.lease = null;
  }
  function compatibility(view) {
    if (view !== current) return;
    clearNative(view);
    view.native = false;
    view.failed = false;
    view.site = null;
    notice.classList.remove("hidden");
    $("web-title").textContent = ui("兼容模式");
    start(view, view.selected);
  }
  function directError(view, message) {
    if (current !== view) return;
    clearNative(view);
    panel.classList.remove("web-loading");
    notice.classList.remove("hidden");
    notice.textContent = message || ui("无法连接预览地址");
    button(ui("重试预览"), () => open(view.link, true));
    button(ui("使用兼容模式"), () => compatibility(view));
  }
  async function direct(view, refreshLink = false) {
    if (!refreshLink) panel.classList.add("web-loading");
    try {
      const grant = await send(view, {action:"proxy", ref:view.site.ref, link:view.link});
      if (current !== view || !view.native) {
        if (!refreshLink) send(view, {action:"release", session:grant.session}).catch(() => {});
        return;
      }
      const url = new URL(grant.url), outside = new URL(grant.external);
      if (url.protocol !== "https:" || url.origin === location.origin || url.origin !== outside.origin ||
          url.pathname !== "/.righty-preview/open" || outside.pathname !== url.pathname) throw Error();
      view.lease = grant.session;
      view.origin = url.origin;
      $("web-external").href = outside.href;
      $("web-native").classList.remove("hidden");
      clearTimeout(view.renew);
      view.renew = setTimeout(() => {
        if (!document.hidden && current === view && view.native) direct(view, true);
      }, (grant.expiresIn - 12) * 1000);
      if (refreshLink) return;
      const frame = document.createElement("iframe");
      frame.title = ui("网页预览");
      frame.referrerPolicy = "no-referrer";
      frame.setAttribute("sandbox", "allow-scripts allow-same-origin allow-forms allow-modals");
      view.frame?.remove();
      view.frame = frame;
      view.ready = false;
      frame.src = grant.url;
      frame.className = "hidden";
      stage.append(frame);
      clearTimeout(view.startup);
      view.startup = setTimeout(() => directError(view), 15000);
    } catch (err) {
      if (!refreshLink && current === view && view.native) directError(view, err.data?.message);
    }
  }
  window.addEventListener("message", event => {
    const view = current;
    if (!view?.frame || view.ready || event.source !== view.frame.contentWindow ||
        event.origin !== view.origin) return;
    if (event.data?.rightyPreview === "expired") return directError(view, ui("预览已结束，请重新打开"));
    if (event.data?.rightyPreview !== "ready") return;
    view.ready = true;
    clearTimeout(view.startup);
    panel.classList.remove("web-loading");
    notice.classList.add("hidden");
    view.frame.classList.remove("hidden");
  });
  $("web-compat").onclick = () => compatibility(current);
  if (android) $("web-external").removeAttribute("target");
  $("web-external").onclick = () => {
    const view = current;
    if (!view) return;
    view.external = true;
    // A browser launch consumes its own ticket. Prepare a new one for the next tap.
    setTimeout(() => { if (current === view && view.native) direct(view, true); }, 0);
  };

  function start(view, site) {
    if (current !== view || view.site) return;
    view.selected = view.site = site;
    notice.textContent = ui("正在打开网页…");
    $("web-url").textContent = "localhost:" + site.port;
    if (view.native) return direct(view);
    tools.classList.remove("hidden");
    action({action:"open", ref:site.ref, link:view.link, ...size(view)});
  }
  async function open(link = "", replace = false) {
    const focus = current?.focus || document.activeElement;
    if (current) close();
    closeSheets();
    $("composer-input").blur();
    const tid = state.currentThreadId;
    const view = current = {tid, focus, link, desktop:false, queue:[], delay:400,
      api:"/api/threads/" + encodeURIComponent(tid) + "/web-preview"};
    if (!android && !replace) history.pushState({...history.state, webPreview:true}, "");
    $("view-thread").setAttribute("inert", "");
    panel.classList.remove("hidden");
    $("web-title").textContent = ui("网页预览");
    $("web-url").textContent = $("project-name").textContent;
    $("web-close").focus({preventScroll:true});
    notice.classList.remove("hidden");
    notice.textContent = ui("正在查找项目服务…");
    try {
      const {sites, native} = await send(view, {action:"list"});
      view.native = native;
      if (current !== view) return;
      if (link) {
        const site = sites.find(s => s.port === Number(new URL(link).port));
        if (!site) return fail(view, ui("开发服务已停止或不属于当前项目"));
        return start(view, site);
      }
      if (!sites.length) return fail(view, ui("没有找到网页服务。请先在当前项目中启动开发服务器。"));
      notice.textContent = ui("选择要预览的服务");
      for (const site of sites) {
        const btn = button("localhost:" + site.port, () => start(view, site));
        const info = document.createElement("small");
        info.textContent = site.name;
        btn.append(info);
      }
    } catch (err) {
      fail(view, err.data?.message || ui("无法读取项目服务"));
    }
  }

  $("web-close").onclick = () => close(true);
  $("web-refresh").onclick = () => {
    if (current?.native && current.site) direct(current);
    else if (current?.session) action({action:"reload"});
    else if (current && !current.busy) open(current.link, true);
  };
  $("web-back").onclick = () => action({action:"back"});
  for (const mode of ["phone", "desktop"]) $("web-" + mode).onclick = () => {
    if (!current?.session || current.desktop === (mode === "desktop")) return;
    keyboard(false);
    zoom(false);
    current.desktop = mode === "desktop";
    action({action:"resize", ...size(current)});
  };
  $("web-keyboard").onclick = () => keyboard(true);
  $("web-done").onclick = () => keyboard(false);
  $("web-erase").onclick = () => {
    if (input.value) input.value = Array.from(input.value).slice(0,-1).join("");
    else action({action:"erase"});
    input.focus();
  };
  function type(enter) {
    action({action:"text", text:input.value, enter});
    keyboard(false);
  }
  $("web-send").onclick = () => type(false);
  input.onkeydown = e => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); type(true); } };

  function point(e) {
    const r = screen.getBoundingClientRect();
    return {x:Math.max(0, Math.min(1, (e.clientX-r.left)/r.width)),
            y:Math.max(0, Math.min(1, (e.clientY-r.top)/r.height))};
  }
  screen.onpointerdown = e => {
    if (!e.isPrimary) return;
    pointer = {id:e.pointerId, ...point(e)};
    screen.setPointerCapture(e.pointerId);
  };
  screen.onpointercancel = () => { pointer = null; };
  screen.onpointerup = e => {
    if (pointer?.id !== e.pointerId) return;
    const {x,y} = pointer, end = point(e);
    pointer = null;
    const dx = x - end.x, dy = y - end.y;
    if (stage.classList.contains("web-zoomed") && Math.abs(dx) > .015 && Math.abs(dx) > Math.abs(dy)) return;
    action(Math.hypot(dx * screen.width, dy * screen.height) < 7 ?
      {action:"tap", x, y} : {action:"scroll", x, y, dx, dy});
  };
  screen.addEventListener("wheel", e => {
    e.preventDefault();
    const limit = v => Math.min(2, Math.max(-2, v));
    action({action:"scroll", ...point(e), dx:limit(e.deltaX/screen.width), dy:limit(e.deltaY/screen.height)});
  }, {passive:false});
  let resizeTimer;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (current?.session && !current.desktop && entry.classList.contains("hidden")) {
        const next = size(current);
        if (next.width !== current.width) action({action:"resize", ...next});
      }
    }, 250);
  });
  document.addEventListener("visibilitychange", () => {
    if (current && !document.hidden && current.session) pump(current);
    if (current?.native && current.ready && !document.hidden) direct(current, true);
  });
  return {open, close, back, active:() => !!current};
}
