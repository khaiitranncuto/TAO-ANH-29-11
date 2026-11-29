(() => {
  if (window.__toolV1RingFlowBridge) return;
  window.__toolV1RingFlowBridge = true;

  const PAGE_SOURCE = "tool-v1-ring-page";
  const EXTENSION_SOURCE = "tool-v1-ring-extension";
  let nativePort = null;
  let nativeRequestSequence = 0;
  const nativeRequests = new Map();

  function rejectNativeRequests(detail) {
    for (const {resolve, timer} of nativeRequests.values()) {
      clearTimeout(timer);
      resolve({ok: false, code: "FLOW_NATIVE_PORT_CLOSED", detail});
    }
    nativeRequests.clear();
  }

  function ensureNativePort() {
    if (nativePort) return nativePort;
    const port = chrome.runtime.connect({name: "FLOW_NATIVE_SESSION"});
    nativePort = port;
    port.onMessage.addListener(message => {
      const requestId = String(message?.requestId || "");
      const request = nativeRequests.get(requestId);
      if (!request) return;
      nativeRequests.delete(requestId);
      clearTimeout(request.timer);
      request.resolve(message.result || {
        ok: false, code: "FLOW_NATIVE_EMPTY_RESPONSE", detail: "Native session không trả dữ liệu"
      });
    });
    port.onDisconnect.addListener(() => {
      const detail = chrome.runtime.lastError?.message || "Native session đã ngắt kết nối";
      // A late disconnect from an obsolete port must not invalidate its replacement.
      if (nativePort !== port) return;
      nativePort = null;
      rejectNativeRequests(detail);
      setTimeout(() => { try { ensureNativePort(); } catch {} }, 1000);
    });
    return port;
  }

  function nativeRequest(type, payload, timeoutMs) {
    return new Promise(resolve => {
      const requestId = `${Date.now()}-${++nativeRequestSequence}`;
      const timer = setTimeout(() => {
        nativeRequests.delete(requestId);
        resolve({ok: false, code: "FLOW_NATIVE_TIMEOUT", detail: "Native session phản hồi quá thời gian"});
      }, timeoutMs);
      nativeRequests.set(requestId, {resolve, timer});
      try {
        ensureNativePort().postMessage({type, requestId, payload});
      } catch (error) {
        clearTimeout(timer);
        nativeRequests.delete(requestId);
        nativePort = null;
        resolve({ok: false, code: "FLOW_NATIVE_PORT_ERROR", detail: String(error?.message || error)});
      }
    });
  }

  const visible = element => {
    if (!element) return false;
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" &&
      style.visibility !== "hidden" && Number(style.opacity || 1) > 0 &&
      !element.closest('[aria-hidden="true"]');
  };

  function deepElements(root = document) {
    const output = [];
    const visit = current => {
      for (const element of current.querySelectorAll("*")) {
        output.push(element);
        if (element.shadowRoot) visit(element.shadowRoot);
      }
    };
    visit(root);
    return output;
  }

  function findPromptBox() {
    const selector = [
      'div.ProseMirror[contenteditable="true"]',
      '[contenteditable="true"][role="textbox"]',
      '[contenteditable="plaintext-only"]',
      '[role="textbox"]:not(input):not(textarea)',
      "textarea"
    ].join(",");
    const candidates = deepElements().filter(element =>
      element.matches?.(selector) && visible(element) && element.getBoundingClientRect().width > 100
    );
    return candidates.sort((a, b) =>
      b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom
    )[0] || null;
  }

  let configuredSettings = "";
  const settingControls = 'button,[role="button"],[role="tab"],[role="option"],[role="menuitem"],[role="menuitemradio"],[role="radio"],[role="combobox"]';
  const settingText = element => ((element?.getAttribute?.("aria-label") || "") + " " +
    (element?.getAttribute?.("data-value") || "") + " " + (element?.id || "") + " " +
    (element?.textContent || "").slice(0, 180)).replace(/\s+/g, " ").trim();
  const settingNodes = root => [...(root || document).querySelectorAll(settingControls)].filter(visible);
  const settingSelected = node => node?.getAttribute("data-state") === "active" ||
    node?.getAttribute("aria-selected") === "true" || node?.getAttribute("aria-checked") === "true";

  function settingComposer() {
    const editor = findPromptBox();
    for (let node = editor?.parentElement, depth = 0; node && depth < 9; node = node.parentElement, depth++) {
      const rect = node.getBoundingClientRect();
      if (rect.width >= 300 && rect.height < 650 &&
          settingNodes(node).some(item => /Nano Banana|Imagen|Veo|Gemini/i.test(settingText(item)))) return node;
    }
    return editor?.parentElement || null;
  }

  function settingMenu() {
    return [...document.querySelectorAll('flow-prompt-box-settings,.cdk-overlay-pane,[role="menu"],[role="dialog"],.DropdownMenuContent,[data-radix-popper-content-wrapper],[data-popper-placement]')]
      .filter(node => visible(node) && node.getBoundingClientRect().width >= 180 &&
        settingNodes(node).some(item => /crop_|16:9|9:16|1:1|4:3|3:4/i.test(settingText(item))))
      .sort((a,b) => a.getBoundingClientRect().width * a.getBoundingClientRect().height -
        b.getBoundingClientRect().width * b.getBoundingClientRect().height)[0] || null;
  }

  function settingModelMatches(text, model) {
    const value = String(text || "").toLowerCase();
    if (model === "nano-banana-2-lite") return /nano\s*banana\s*2\s*lite/i.test(value);
    if (model === "nano-banana-pro") return /nano\s*banana(?:\s*2)?\s*pro/i.test(value);
    if (model === "nano-banana-2") return /nano\s*banana\s*2/i.test(value) && !/lite|pro/i.test(value);
    return model === "auto";
  }

  function settingOptionMatches(node, kind, wanted) {
    const text = settingText(node);
    const value = text.toLowerCase().replace(/\s+/g, "");
    if (kind === "image") return /image|h\u00ecnh\s*\u1ea3nh/i.test(text) && !/video|veo/i.test(text);
    if (kind === "model") return settingModelMatches(text, wanted);
    if (kind === "model-dropdown") return /Nano Banana|Imagen|arrow_drop_down/i.test(text) && !/crop_|16:9|x2|x3|x4/i.test(text);
    if (kind === "aspect") {
      const tokens = {
        "16:9": ["crop_16_9", "image_aspect_ratio_16_9", "16:9"],
        "4:3": ["crop_landscape", "image_aspect_ratio_4_3", "4:3"],
        "1:1": ["crop_square", "image_aspect_ratio_1_1", "1:1"],
        "3:4": ["crop_portrait", "image_aspect_ratio_3_4", "3:4"],
        "9:16": ["crop_9_16", "image_aspect_ratio_9_16", "9:16"]
      }[wanted] || [];
      return tokens.some(token => value.includes(token.toLowerCase().replace(/\s+/g, "")));
    }
    if (kind === "outputs") {
      const number = String(wanted);
      // Angular assigns an unrelated mat-button-toggle ID. Read the label
      // independently, and also accept x1/x2 embedded in the composer chip.
      const label = ((node.getAttribute("aria-label") || "") + " " + (node.textContent || ""));
      return new RegExp(`(?:^|\\s)(?:${number}x|x${number})(?=$|\\s)`, "i").test(label.trim()) ||
        label.trim() === number || new RegExp(`trigger-(?:${number}|x${number}|${number}x)(?:$|[^0-9])`, "i").test(node.id || "");
    }
    return false;
  }

  function settingActive(kind, wanted) {
    if (kind === "model") return settingNodes(settingComposer()).some(node =>
      /Nano Banana|Imagen/i.test(settingText(node)) && settingModelMatches(settingText(node), wanted));
    const menu = settingMenu();
    const selected = menu ? settingNodes(menu).filter(node => settingSelected(node) &&
      (kind === "aspect" ? /crop_|aspect_ratio|16:9|9:16|1:1|4:3|3:4/i.test(settingText(node)) :
        [1, 2, 3, 4].some(count => settingOptionMatches(node, "outputs", count)))) : [];
    if (selected.length) return selected.some(node => settingOptionMatches(node, kind, wanted));
    const composer = settingComposer();
    const chips = settingNodes(composer);
    if (chips.some(node => settingOptionMatches(node, kind, wanted))) return true;
    return false;
  }

  function settingImageModeActive() {
    const menu = settingMenu();
    if (menu) {
      const modes = settingNodes(menu).filter(node => settingSelected(node) &&
        /image|h\u00ecnh\s*\u1ea3nh|video/i.test(settingText(node)));
      if (modes.length) return modes.some(node => settingOptionMatches(node, "image"));
    }
    const composer = settingComposer();
    const control = settingNodes(composer).filter(node =>
      /Nano Banana|Imagen|Veo|Gemini|crop_|16:9|1x|x2|x3|x4/i.test(settingText(node)))
      .sort((a, b) => b.getBoundingClientRect().right - a.getBoundingClientRect().right)[0];
    const label = settingText(control);
    return /Nano Banana|Imagen|Image/i.test(label) && !/Veo|Video/i.test(label);
  }

  async function settingClick(node, label = settingText(node)) {
    if (!node || !visible(node)) throw new Error(`Flow option ${label} is no longer visible`);
    node.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
    const recenterAt = Date.now() + 300;
    let recentered = false;
    // Wait for layout/overlay animations before taking native coordinates.
    const point = await settingWait(() => {
      if (!node.isConnected) return null;
      if (!recentered && Date.now() >= recenterAt) {
        recentered = true;
        node.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
      }
      const rect = node.getBoundingClientRect();
      const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
      const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
      if (right <= left || bottom <= top) return null;
      // Use an exposed part of the control if a tooltip covers its centre.
      // Never click through another element.
      for (const [fx, fy] of [[.5,.5],[.15,.5],[.85,.5],[.5,.15],[.5,.85],[.15,.15],[.85,.15],[.15,.85],[.85,.85]]) {
        const x = left + (right - left) * fx, y = top + (bottom - top) * fy;
        const hit = document.elementFromPoint(x, y);
        if (hit && (hit === node || node.contains(hit))) return {x, y};
      }
      return null;
    }, `Flow option ${label} is covered or outside the viewport`, 3000);
    const response = await nativeRequest("FLOW_NATIVE_CLICK", {
      point
    }, 10000);
    if (!response?.ok) throw new Error(response?.detail || "Flow option click failed");
    await new Promise(resolve => setTimeout(resolve, 500));
    return true;
  }

  async function settingWait(read, detail, timeoutMs = 8000) {
    const deadline = Date.now() + timeoutMs;
    do {
      const result = read();
      if (result) return result;
      await new Promise(resolve => setTimeout(resolve, 120));
    } while (Date.now() < deadline);
    throw new Error(detail);
  }

  function settingTrigger() {
    const composer = settingComposer();
    return settingNodes(composer).find(node => node.matches('.settings-trigger-button')) ||
      settingNodes(composer).filter(node =>
        /Nano Banana|Imagen|Veo|Gemini|crop_|16:9|1x|x2|x3|x4/i.test(settingText(node)))
        .sort((a,b) => b.getBoundingClientRect().right - a.getBoundingClientRect().right)[0];
  }

  async function settingCloseMenus() {
    for (let i = 0; i < 3 && settingMenu(); i++) {
      const result = await nativeRequest("FLOW_NATIVE_ESCAPE", {}, 10000);
      if (!result?.ok) throw new Error(result?.detail || "Cannot close Flow settings");
      await new Promise(resolve => setTimeout(resolve, 180));
    }
    if (settingMenu()) throw new Error("Flow settings still covers the prompt editor");
  }

  async function settingOpenMenu() {
    if (settingMenu()) return settingMenu();
    const control = await settingWait(settingTrigger, "Cannot find Flow settings control");
    await settingClick(control, "settings menu");
    return settingWait(settingMenu, "Flow settings menu did not open");
  }

  async function settingSelect(kind, wanted) {
    let menu = await settingOpenMenu();
    if (kind === "model") {
      const dropdown = settingNodes(menu).find(node => settingOptionMatches(node, "model-dropdown"));
      if (!dropdown) throw new Error("Flow model dropdown not found");
      await settingClick(dropdown, `model menu for ${wanted}`);
      menu = await settingWait(() => [...document.querySelectorAll('[role="menu"],.cdk-overlay-pane,[data-radix-popper-content-wrapper],[data-popper-placement]')]
        .filter(node => visible(node) && !node.contains(dropdown) &&
          settingNodes(node).some(item => settingOptionMatches(item, "model", wanted)))
        .sort((a,b) => a.getBoundingClientRect().height - b.getBoundingClientRect().height)[0],
        "Flow model choices did not open");
    }
    const candidates = settingNodes(menu).filter(node => settingOptionMatches(node, kind, wanted));
    const option = candidates.sort((a,b) => {
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
      return ra.width * ra.height - rb.width * rb.height;
    })[0];
    if (!option) throw new Error(`Flow option ${kind}=${wanted} not found`);
    if (!settingSelected(option)) await settingClick(option, `${kind}=${wanted}`);
    await settingWait(() => settingActive(kind, wanted), `Flow ${kind} did not change to ${wanted}`);
  }

  async function configureSettings(settings = {}) {
    const desired = {
      model: String(settings.model || "auto"),
      aspect: String(settings.aspectRatio || "auto"),
      outputs: String(settings.outputCount || 1)
    };
    const signature = JSON.stringify([location.origin + location.pathname, desired]);
    // Closed composer chips may omit aspect/output labels. Reuse settings
    // verified in this document until navigation, configuration or menu edits.
    if (configuredSettings === signature && findPromptBox()?.isConnected) {
      await settingCloseMenus();
      return {ok: true, cached: true};
    }
    configuredSettings = "";
    const menu = await settingOpenMenu();
    const imageTab = settingNodes(menu).find(node => settingOptionMatches(node, "image"));
    if (imageTab && !settingSelected(imageTab)) await settingClick(imageTab, "image mode");
    await settingWait(settingImageModeActive, "Flow image mode could not be verified");
    if (desired.model !== "auto" && !settingActive("model", desired.model)) {
      await settingSelect("model", desired.model);
    }
    if (desired.aspect !== "auto" && !settingActive("aspect", desired.aspect)) {
      await settingSelect("aspect", desired.aspect);
    }
    if (!settingActive("outputs", desired.outputs)) {
      await settingSelect("outputs", desired.outputs);
    }
    if (desired.model !== "auto" && !settingActive("model", desired.model)) throw new Error(`Flow model mismatch: ${desired.model}`);
    if (desired.aspect !== "auto" && !settingActive("aspect", desired.aspect)) throw new Error(`Flow aspect mismatch: ${desired.aspect}`);
    if (!settingActive("outputs", desired.outputs)) throw new Error(`Flow output count mismatch: ${desired.outputs}`);
    await settingCloseMenus();
    configuredSettings = signature;
    return {ok: true, settings: desired};
  }

  document.addEventListener("click", event => {
    const target = event.target;
    if (target?.closest?.(settingControls) &&
        (settingMenu() || target.closest('.settings-trigger-button'))) {
      configuredSettings = "";
    }
  }, true);

  let cardSequence = 0;
  function cardRoot(element) {
    const explicit = element.closest('[data-generation-id],[data-card-id],[data-testid="generation-card"]');
    if (explicit) return explicit;
    let card = element;
    for (let parent = element.parentElement, depth = 0; parent && depth < 6; parent = parent.parentElement, depth++) {
      const bounds = parent.getBoundingClientRect();
      if (bounds.width > 1000 || bounds.height > 900 || parent.querySelectorAll('img,video,canvas').length > 4 ||
          parent.querySelector('[contenteditable="true"],textarea')) break;
      card = parent;
    }
    return card;
  }
  function cardId(card) {
    const provider = card.getAttribute('data-generation-id') || card.getAttribute('data-card-id');
    if (!card.dataset.toolCardId) card.dataset.toolCardId = provider ? `provider:${provider}` : `card:${Date.now()}:${++cardSequence}`;
    return card.dataset.toolCardId;
  }

  function snapshot() {
    const errorPatterns = [
      "something went wrong", "couldn’t generate", "couldn't generate", "failed to generate",
      "generation failed", "error generating", "try again", "thử lại", "không thể tạo", "đã xảy ra lỗi"
    ];
    const abnormalPatterns = [
      "unusual activity", "suspicious activity", "hoạt động bất thường",
      "browser extensions that modify the page", "tiện ích trình duyệt sửa đổi trang"
    ];
    const errors = [...document.querySelectorAll('[role="alert"],[aria-live="assertive"],[class*="error"],button')]
      .filter(element => visible(element) && errorPatterns.some(pattern =>
        (element.innerText || element.textContent || element.getAttribute("aria-label") || "").toLowerCase().includes(pattern)
      ))
      .map(element => (element.innerText || element.textContent || element.getAttribute("aria-label") || "").trim().slice(0, 300));

    const warnings = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    let scanned = 0;
    while ((node = walker.nextNode()) && scanned++ < 20000) {
      const text = (node.nodeValue || "").trim().toLowerCase();
      const parent = node.parentElement;
      if (text && text.length <= 700 && parent && !parent.closest('[contenteditable="true"]') &&
          visible(parent) && abnormalPatterns.some(pattern => text.includes(pattern))) {
        warnings.push(text.slice(0, 500));
      }
    }
    const allMedia = [...document.querySelectorAll("img,video,canvas")];
    const isLoadingNode = element => {
      if (!visible(element)) return false;
      if (element.getAttribute("aria-busy") === "true" || element.getAttribute("data-loading") === "true") return true;
      const value = Number(element.getAttribute("aria-valuenow"));
      return !Number.isFinite(value) || value < 100;
    };
    const tagOrdinals = {IMG: 0, VIDEO: 0, CANVAS: 0};
    const indexedMedia = allMedia.map(element => {
      const tagIndex = tagOrdinals[element.tagName] || 0;
      tagOrdinals[element.tagName] = tagIndex + 1;
      return {element, tagIndex};
    });
    const results = indexedMedia.filter(({element}) => {
      if (!visible(element)) return false;
      const rect = element.getBoundingClientRect();
      const width = element.naturalWidth || element.videoWidth || element.width || rect.width;
      const height = element.naturalHeight || element.videoHeight || element.height || rect.height;
      const url = element.currentSrc || element.src || element.poster || "";
      return !/placeholder|perlin|skeleton|shimmer|googleusercontent\.com\/a\//i.test(url) &&
        Math.max(width, height) >= 384 && Math.min(width, height) >= 160 &&
        rect.width >= 120 && rect.height >= 90;
    }).map(({element, tagIndex}) => {
      const rect = element.getBoundingClientRect();
      const url = element.currentSrc || element.src || element.poster || "";
      const width = element.naturalWidth || element.videoWidth || element.width || rect.width;
      const height = element.naturalHeight || element.videoHeight || element.height || rect.height;
      const key = url || `canvas:${tagIndex}:${width}x${height}:${Math.round(rect.x)}:${Math.round(rect.y)}`;
      const card = cardRoot(element);
      const loading = [...card.querySelectorAll('[role="progressbar"],[aria-busy="true"],[data-loading="true"]')]
        .some(isLoadingNode) || /(?:^|\s)(?:[0-9]|[1-9][0-9])\s*%/.test(card.textContent || "");
      return {
        key, url, cardId: cardId(card), taskId: card.dataset.toolTaskId || '',
        tag: element.tagName, tagIndex, naturalWidth: width, naturalHeight: height,
        loading,
        x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height)
      };
    });
    const progressNodes = [...document.querySelectorAll(
      '[role="progressbar"],[aria-busy="true"],[data-loading="true"]'
    )].filter(element => {
      if (!visible(element)) return false;
      if (element.getAttribute("aria-busy") === "true" || element.getAttribute("data-loading") === "true") return true;
      const value = Number(element.getAttribute("aria-valuenow"));
      return !Number.isFinite(value) || value < 100;
    });
    const busyButtons = [...document.querySelectorAll('button,[role="button"]')].filter(element => {
      if (!visible(element)) return false;
      const text = ((element.getAttribute("aria-label") || "") + " " +
        (element.textContent || "")).toLowerCase();
      return /stop generating|cancel generation|dừng tạo|hủy tạo/.test(text);
    });

    const cardRoots = new Set([...allMedia, ...progressNodes].filter(visible).map(cardRoot));
    const cards = [...cardRoots].map(card => ({id: cardId(card), taskId: card.dataset.toolTaskId || '',
      urls: results.filter(item => item.cardId === cardId(card)).map(item => item.url)}));
    const loginRequired = /accounts\.google\.com/i.test(location.href) ||
      [...document.querySelectorAll('button,a,[role="button"]')].filter(visible).some(node =>
        /^(sign in|sign in with google|đăng nhập|đăng nhập bằng google)$/i.test((node.textContent || '').trim()));
    const verificationRequired = /\/challenge(?:\/|\?|$)|captcha/i.test(location.href) ||
      [...document.querySelectorAll('iframe[src*="captcha" i],iframe[title*="captcha" i]')].some(visible);
    return {
      loginRequired, verificationRequired,
      cards,
      resultCount: results.length,
      resultKeys: results.map(item => item.key),
      results,
      busy: progressNodes.length > 0 || busyButtons.length > 0,
      errorKeys: errors.map(value => value.toLowerCase()),
      errors,
      sourceWarningKeys: warnings,
      sourceWarnings: warnings,
      activeSourceWarnings: [...document.querySelectorAll('[role="alert"],[aria-live="assertive"]')]
        .filter(element => visible(element) && abnormalPatterns.some(pattern =>
          (element.textContent || "").toLowerCase().includes(pattern)))
        .map(element => (element.textContent || "").trim().slice(0, 500))
    };
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type === 'FLOW_BIND_TASK') {
      for (const node of document.querySelectorAll('[data-tool-card-id]')) {
        if ((message.cardIds || []).includes(node.dataset.toolCardId)) node.dataset.toolTaskId = message.taskId;
      }
      sendResponse({ok:true}); return false;
    }
    if (message?.type === "FLOW_CONFIGURE_SETTINGS") {
      configureSettings(message.settings).then(sendResponse, error => sendResponse({
        ok: false, code: "FLOW_SETTINGS_FAILED", detail: String(error?.message || error)
      }));
      return true;
    }
    if (message?.type !== "FLOW_PAGE_SNAPSHOT") return false;
    try {
      sendResponse({ok: true, snapshot: snapshot(), version: "1.5.1"});
    } catch (error) {
      sendResponse({ok: false, code: "FLOW_SNAPSHOT_FAILED", detail: String(error?.message || error)});
    }
    return false;
  });

  window.addEventListener("message", async event => {
    const message = event.data;
    if (event.source !== window || message?.source !== PAGE_SOURCE || !message.id) return;
    let result;
    try {
      if (message.action === "ping") result = {ok: true, bridge: "flow-content.js", version: "1.5.1"};
      else if (message.action === "nativePing") result = await chrome.runtime.sendMessage({type: "FLOW_NATIVE_PING"});
      else if (message.action === "snapshot") result = {ok: true, snapshot: snapshot()};
      else if (message.action === "pipelineStart") {
        const baseline = snapshot();
        const editor = findPromptBox();
        if (!editor) {
          result = {ok: false, code: "FLOW_PROMPT_NOT_READY", detail: "Ô Prompt chưa sẵn sàng"};
        } else {
          result = await nativeRequest("FLOW_PIPELINE_START", {
            ...(message.payload || {}), baseline
          }, 12000);
        }
      }
      else if (message.action === "pipelineStatus") {
        result = await nativeRequest("FLOW_PIPELINE_STATUS", message.payload || {}, 8000);
      }
      else if (message.action === "pipelineCancel") {
        result = await nativeRequest("FLOW_PIPELINE_CANCEL", message.payload || {}, 8000);
      }
      else result = {ok: false, code: "FLOW_BRIDGE_UNKNOWN_ACTION", detail: `Không hỗ trợ ${message.action}`};
    } catch (error) {
      result = {ok: false, code: "FLOW_BRIDGE_ERROR", retrySafe: true,
        detail: String(error?.message || error || "Flow bridge thất bại")};
    }
    window.postMessage({source: EXTENSION_SOURCE, id: message.id, result}, "*");
  });
  // A live port alone does not send traffic. Keep it active across long Flow
  // renders and reconnect when the MV3 worker is restarted.
  setInterval(() => {
    try { ensureNativePort().postMessage({type: "FLOW_HEARTBEAT"}); } catch {}
  }, 20000);
})();
