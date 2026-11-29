const attachedTabs = new Set();
let nativeSessionTail = Promise.resolve();
const pipelineTasks = new Map();
const TASK_STORE_KEY = "flowPipelineLedger";
let taskStoreReady = Promise.resolve();
let taskWriteTail = Promise.resolve();

const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

function chromeError(prefix) {
  const message = chrome.runtime.lastError?.message || "unknown Chrome extension error";
  return new Error(`${prefix}: ${message}`);
}

function attachDebugger(tabId) {
  if (attachedTabs.has(tabId)) return Promise.resolve();
  return new Promise((resolve, reject) => {
    chrome.debugger.attach({tabId}, "1.3", () => {
      if (chrome.runtime.lastError) {
        const message = chrome.runtime.lastError.message || "";
        if (!/already attached/i.test(message)) {
          reject(chromeError("Không thể gắn native session"));
          return;
        }
      }
      attachedTabs.add(tabId);
      resolve();
    });
  });
}

function detachDebugger(tabId) {
  if (!attachedTabs.has(tabId)) return Promise.resolve();
  return new Promise((resolve) => {
    chrome.debugger.detach({tabId}, () => {
      attachedTabs.delete(tabId);
      void chrome.runtime.lastError;
      resolve();
    });
  });
}

function command(tabId, method, params = {}) {
  return new Promise((resolve, reject) => {
    chrome.debugger.sendCommand({tabId}, method, params, (result) => {
      if (chrome.runtime.lastError) {
        reject(chromeError(`Native command ${method} thất bại`));
        return;
      }
      resolve(result || {});
    });
  });
}

async function activateFlowTabForNative(tabId, runMode = "hidden_desktop") {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) throw new Error("Flow tab closed before native input");
  await chrome.tabs.update(tabId, {active: true}).catch(() => {});
  if (runMode === "minimized_taskbar" && tab.windowId != null) {
    const window = await chrome.windows.get(tab.windowId).catch(() => null);
    if (window && window.state !== "minimized") {
      await chrome.windows.update(tab.windowId, {
        state: "minimized", focused: false
      }).catch(() => {});
    }
  }
  await wait(260);
}

async function mouseClick(tabId, point) {
  const x = Number(point?.x || 0);
  const y = Number(point?.y || 0);
  if (!(x > 0 && y > 0)) throw new Error("Tọa độ thao tác Flow không hợp lệ");
  await command(tabId, "Input.dispatchMouseEvent", {type: "mouseMoved", x, y});
  await command(tabId, "Input.dispatchMouseEvent", {
    type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1
  });
  await command(tabId, "Input.dispatchMouseEvent", {
    type: "mouseReleased", x, y, button: "left", buttons: 0, clickCount: 1
  });
}

async function keyEvent(tabId, type, key, code, virtualKeyCode, modifiers = 0) {
  await command(tabId, "Input.dispatchKeyEvent", {
    type, key, code, modifiers,
    windowsVirtualKeyCode: virtualKeyCode,
    nativeVirtualKeyCode: virtualKeyCode
  });
}

async function replacePromptNative(tabId, promptPoint, prompt) {
  await mouseClick(tabId, promptPoint);
  // Let ProseMirror accept native focus before replacing its value. Sending
  // Ctrl+A immediately is unreliable in hidden/minimized browser windows.
  await wait(120);
  await keyEvent(tabId, "rawKeyDown", "Control", "ControlLeft", 17, 2);
  await keyEvent(tabId, "rawKeyDown", "a", "KeyA", 65, 2);
  await keyEvent(tabId, "keyUp", "a", "KeyA", 65, 2);
  await keyEvent(tabId, "keyUp", "Control", "ControlLeft", 17, 0);
  await keyEvent(tabId, "rawKeyDown", "Backspace", "Backspace", 8, 0);
  await keyEvent(tabId, "keyUp", "Backspace", "Backspace", 8, 0);
  await wait(40);
  await command(tabId, "Input.insertText", {text: String(prompt || "")});
}

function generateProbeExpression(checkPrompt, expectedPrompt = null) {
  return `(() => {
  const visible = e => {
    if (!e) return false;
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  const label = e => ((e.getAttribute?.('aria-label') || '') + ' ' +
    (e.getAttribute?.('title') || '') + ' ' + (e.getAttribute?.('data-value') || '') + ' ' +
    (e.textContent || ''))
    .replace(/\\s+/g, ' ').trim();
  const editors = [...document.querySelectorAll(
    'div.ProseMirror[contenteditable="true"], [contenteditable="true"][role="textbox"], ' +
    '[contenteditable="plaintext-only"], [role="textbox"]:not(input):not(textarea), textarea'
  )].filter(visible);
  const editor = editors[editors.length - 1] || null;
  // A long ProseMirror document can extend thousands of pixels above its
  // scroll container. Click only the intersection visible inside ancestors.
  const editorPoint = (() => {
    if (!editor) return null;
    const r = editor.getBoundingClientRect();
    let left = Math.max(0, r.left), top = Math.max(0, r.top);
    let right = Math.min(innerWidth, r.right), bottom = Math.min(innerHeight, r.bottom);
    for (let parent = editor.parentElement; parent; parent = parent.parentElement) {
      const s = getComputedStyle(parent), pr = parent.getBoundingClientRect();
      if (/auto|scroll|hidden|clip/.test(s.overflowX)) {left = Math.max(left, pr.left); right = Math.min(right, pr.right);}
      if (/auto|scroll|hidden|clip/.test(s.overflowY)) {top = Math.max(top, pr.top); bottom = Math.min(bottom, pr.bottom);}
    }
    return right > left && bottom > top ? {x: (left + right) / 2, y: (top + bottom) / 2} : null;
  })();
  const promptReady = ${checkPrompt
    ? "!!editor && !!((editor.matches('textarea,input') ? editor.value : editor.textContent) || '').trim()"
    : "!!editor"};
  const normalizePrompt = value => String(value || '').replace(/\\r\\n?/g, '\\n').replace(/\\s+/g, ' ').trim();
  const expectedPrompt = ${JSON.stringify(expectedPrompt)};
  const promptMatches = expectedPrompt === null ? null : !!editor &&
    normalizePrompt(editor.matches('textarea,input') ? editor.value : editor.innerText) === normalizePrompt(expectedPrompt);
  // Do not read innerText from a composer ancestor: it includes the complete
  // prompt and repeatedly forced expensive layout for 15k+ character styles.
  let composer = editor;
  for (let node = editor; node && node !== document.body; node = node.parentElement) {
    const r = node.getBoundingClientRect?.() || {};
    const controls = node.querySelectorAll?.('button,[role="button"]') || [];
    if (r.width >= 300 && r.height >= 70 && r.height <= 700 && controls.length >= 2) composer = node;
  }
  const nodes = composer
    ? [...composer.querySelectorAll('button,[role="button"]')].filter(visible)
    : [];
  const explicit = nodes.find(e => e.matches?.('button.generate-icon-button')) || nodes.find(e =>
    /generate|create|bắt đầu tạo|tạo ảnh|arrow_forward|send|gửi/i.test(label(e))
  );
  const fallback = nodes.filter(e => {
    const r = e.getBoundingClientRect(), text = label(e);
    return r.width >= 22 && r.height >= 22 &&
      !/Nano Banana|Imagen|1x|x1|x2|x3|x4|Tác nhân|Agent|crop_|16:9|9:16|1:1|4:3|3:4/i.test(text);
  }).sort((a, b) => b.getBoundingClientRect().right - a.getBoundingClientRect().right)[0];
  const button = explicit || fallback || null;
  if (!button) return {promptReady, promptMatches, editorPoint, buttonReady: false, detail: 'Không tìm thấy nút Bắt đầu tạo'};
  const r = button.getBoundingClientRect();
  const disabled = button.disabled || button.getAttribute('aria-disabled') === 'true' ||
    button.getAttribute('data-disabled') === 'true';
  return {promptReady, promptMatches, buttonReady: !disabled, editorPoint,
    x: r.left + r.width / 2, y: r.top + r.height / 2,
    detail: disabled ? 'Nút Bắt đầu tạo chưa sẵn sàng' : ''};
})()`;
}

async function probeGenerate(tabId, checkPrompt = false, expectedPrompt = null) {
  const response = await command(tabId, "Runtime.evaluate", {
    expression: generateProbeExpression(checkPrompt, expectedPrompt),
    returnByValue: true,
    awaitPromise: false
  });
  return response?.result?.value || {};
}

async function submitInNativeSession(tabId, payload) {
  await activateFlowTabForNative(tabId, payload.runMode);
  await attachDebugger(tabId);
  try {
    await command(tabId, "Emulation.setFocusEmulationEnabled", {enabled: true});
    try {
      await command(tabId, "Page.setWebLifecycleState", {state: "active"});
    } catch (_error) {
      // Some Chromium builds do not expose this optional lifecycle command.
    }
    await keyEvent(tabId, "rawKeyDown", "Escape", "Escape", 27, 0).catch(() => {});
    await keyEvent(tabId, "keyUp", "Escape", "Escape", 27, 0).catch(() => {});
    await wait(180);
    const fresh = await probeGenerate(tabId);
    if (!fresh.editorPoint) throw new Error("Flow prompt editor not found after option setup");
    await replacePromptNative(tabId, fresh.editorPoint, payload.prompt);

    // Verify the large prompt once. Later probes inspect only the small button.
    await wait(700);
    let state = await probeGenerate(tabId, true, payload.prompt);
    if (!state.promptMatches) {
      // Retry replacement once before any Generate click. Never submit a
      // truncated prompt or an old prompt left in the editor.
      const point = (await probeGenerate(tabId)).editorPoint;
      if (point) await replacePromptNative(tabId, point, payload.prompt);
      await wait(700);
      state = await probeGenerate(tabId, true, payload.prompt);
    }
    if (!state.promptMatches) throw Object.assign(
      new Error("Flow chưa nhận đủ prompt; đã dừng trước khi bấm Generate"),
      {code: "FLOW_PROMPT_MISMATCH", retrySafe: true}
    );
    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
      if (state.buttonReady) break;
      await wait(400);
      state = await probeGenerate(tabId, false);
    }
    if (!state.buttonReady) throw new Error(state.detail || "Nút Bắt đầu tạo chưa sẵn sàng");
    if (payload.cancelled) throw Object.assign(new Error("Đã dừng theo yêu cầu"), {code: "FLOW_PIPELINE_CANCELLED"});
    // Persist the intent before clicking. A worker restart from this point
    // onward may only monitor the existing generation, never click again.
    await updatePipelineTask(payload, {submissionIntent: true, submittedAt: Date.now(), retrySafe: false});
    await mouseClick(tabId, state);
    await updatePipelineTask(payload, {dispatched: true});
    const baselineKeys = new Set(payload.baseline?.resultKeys || []);
    const baselineErrors = new Set(payload.baseline?.errorKeys || []);
    const confirmationDeadline = Date.now() + 15000;
    let confirmed = false;
    while (Date.now() < confirmationDeadline) {
      await wait(500);
      const promptState = await probeGenerate(tabId, true).catch(() => ({}));
      const current = await pageSnapshot(tabId).catch(() => ({}));
      const newResult = (current.resultKeys || []).some(key => !baselineKeys.has(key));
      const newError = (current.errorKeys || []).some(key => !baselineErrors.has(key));
      if (!promptState.promptReady || current.busy || newResult || newError) {
        confirmed = true;
        break;
      }
    }
    if (!confirmed) {
      const error = new Error("Flow did not confirm Generate; prompt remained in composer");
      error.code = "FLOW_GENERATE_NOT_SUBMITTED";
      throw error;
    }
    return {
      ok: true,
      submitted: true,
      nativeSession: true,
      taskId: String(payload.taskId || ""),
      promptChars: String(payload.prompt || "").length
    };
  } finally {
    await detachDebugger(tabId);
  }
}

function withNativeSession(task) {
  const previous = nativeSessionTail.catch(() => undefined);
  let release;
  nativeSessionTail = new Promise(resolve => { release = resolve; });
  // A queued task may time out, but it must not release the current owner's
  // lock while native input is still running.
  let timer;
  const acquired = Promise.race([previous, new Promise((_, reject) => {
    timer = setTimeout(() => reject(Object.assign(new Error('Native session queue timeout'),
      {code:'FLOW_NATIVE_QUEUE_TIMEOUT',retrySafe:true})), 150000);
  })]);
  return acquired.then(task).finally(() => {
    clearTimeout(timer);
    previous.finally(release);
  });
}

function pageSnapshot(tabId) {
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tabId, {type: "FLOW_PAGE_SNAPSHOT"}, response => {
      if (chrome.runtime.lastError) {
        reject(chromeError("flow-content.js không phản hồi"));
        return;
      }
      if (!response?.ok) {
        reject(new Error(response?.detail || "Flow không trả snapshot"));
        return;
      }
      resolve(response.snapshot || {});
    });
  });
}

function configureFlowSettings(tabId, settings) {
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tabId, {type: "FLOW_CONFIGURE_SETTINGS", settings}, response => {
      if (chrome.runtime.lastError) return reject(chromeError("Flow settings content script unavailable"));
      if (!response?.ok) return reject(Object.assign(
        new Error(response?.detail || "Flow settings could not be verified"),
        {code: response?.code || "FLOW_SETTINGS_FAILED", retrySafe: true}
      ));
      resolve(response);
    });
  });
}

function publicPipelineTask(task) {
  if (!task) return {ok: false, code: "FLOW_PIPELINE_NOT_FOUND", detail: "Không tìm thấy nhiệm vụ Flow"};
  return {
    ok: task.state !== "error" && task.state !== "cancelled",
    accepted: true,
    taskId: task.taskId,
    state: task.state,
    submitted: Boolean(task.submitted || task.submissionIntent),
    dispatched: Boolean(task.dispatched),
    createdAt: task.createdAt,
    updatedAt: task.updatedAt,
    results: task.results || [],
    code: task.code || "",
    detail: task.detail || "",
    retrySafe: task.retrySafe !== false
  };
}

function updatePipelineTask(task, values) {
  Object.assign(task, values, {updatedAt: Date.now()});
  const valuesToStore = [...pipelineTasks.values()];
  const records = [...valuesToStore.filter(value => !["done", "error", "cancelled"].includes(value.state)),
    ...valuesToStore.filter(value => ["done", "error", "cancelled"].includes(value.state)).slice(-40)].map(value => {
    const {prompt, ...record} = value;
    return record;
  });
  const write = taskWriteTail.catch(() => {}).then(() => chrome.storage.session.set({[TASK_STORE_KEY]: records}));
  taskWriteTail = write;
  return write.then(() => { void notifyPipelineTask(task); });
}

async function notifyPipelineTask(task) {
  if (!task.callbackToken) return;
  try {
    await fetch("http://127.0.0.1:5050/api/flow/task-state", {
      method: "POST", headers: {"Content-Type": "application/json"}, credentials: "omit",
      body: JSON.stringify({taskId: task.taskId, token: task.callbackToken, result: publicPipelineTask(task)}),
      signal: AbortSignal.timeout(4000)
    });
  } catch {} // The ledger remains authoritative if the local UI reconnects.
}

function freshValues(baseline = [], current = []) {
  const counts = new Map();
  for (const value of baseline) counts.set(value, (counts.get(value) || 0) + 1);
  return current.filter(value => {
    const count = counts.get(value) || 0;
    if (count) { counts.set(value, count - 1); return false; }
    return true;
  });
}

function inspectFlowProgress(task, current, progress, now = Date.now()) {
  const baseline = task.baseline || {};
  if (current.loginRequired) return {error:'Flow yêu cầu đăng nhập',code:'FLOW_LOGIN_REQUIRED',retrySafe:false};
  if (current.verificationRequired) return {error:'Flow yêu cầu xác minh',code:'FLOW_VERIFICATION_REQUIRED',retrySafe:false};
  const warning = (current.activeSourceWarnings || [])[0] ||
    freshValues(baseline.sourceWarnings, current.sourceWarnings)[0];
  if (warning) return {error: warning, code: "FLOW_ABNORMAL_ACTIVITY", retrySafe: false};
  const oldKeys = new Set(baseline.resultKeys || []);
  const results = (current.results || []).filter(item => !oldKeys.has(item.key) && !item.loading);
  const present = new Set(results.map(item => item.key));
  for (const key of Object.keys(progress.firstSeen)) if (!present.has(key)) delete progress.firstSeen[key];
  for (const item of results) if (progress.firstSeen[item.key] == null) progress.firstSeen[item.key] = now;
  const stable = results.filter(item => now - progress.firstSeen[item.key] >= 10000);
  const errors = freshValues(baseline.errorKeys, current.errorKeys);
  const terminal = errors.find(text => /out of credits|usage limit|weekly limit|quota|hết lượt|hết tín dụng|giới hạn hàng tuần/i.test(text));
  if (terminal) return {error: terminal, code: "FLOW_ACCOUNT_LIMIT", retrySafe: false};
  const verification = errors.find(text => /verify your age|confirm your age|xác minh tuổi|xác nhận tuổi|captcha/i.test(text));
  if (verification) return {error: verification, code: "FLOW_VERIFICATION_REQUIRED", retrySafe: false};
  const signature = errors.slice().sort().join("|");
  if (signature !== progress.errorSignature) {
    progress.errorSignature = signature;
    progress.errorSince = signature ? now : null;
  }
  const longEnough = now - task.submittedAt >= 22000;
  if (stable.length === Math.max(1, Number(task.expectedCount || 1)) &&
      results.length === stable.length && !current.busy && longEnough) {
    if (progress.readySince == null) progress.readySince = now;
    if (now - progress.readySince >= 9000) return {results: stable.slice(0, Number(task.expectedCount || 1))};
  } else progress.readySince = null;
  // Give transient failure cards time to settle, and always prefer a real
  // result over an error in a neighboring slot.
  if (!results.length && errors.length && !current.busy && longEnough && now - progress.errorSince >= 25000) {
    return {error: errors[0], code: "FLOW_GENERATION_FAILED", retrySafe: true};
  }
  return {};
}

function waitForDownload(downloadId, timeoutMs = 90000) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const startedAt = Date.now();
    let pollTimer;
    const timer = setTimeout(() => finish(new Error("Tải ảnh Flow quá thời gian")), timeoutMs);
    const finish = error => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      clearInterval(pollTimer);
      chrome.downloads.onChanged.removeListener(listener);
      if (error) reject(error);
      else chrome.downloads.search({id: downloadId}, items => {
        if (chrome.runtime.lastError || !items?.[0]?.filename) {
          reject(chromeError("Không đọc được file ảnh đã tải"));
        } else resolve(items[0]);
      });
    };
    const listener = delta => {
      if (delta.id !== downloadId || !delta.state) return;
      if (delta.state.current === "complete") finish();
      else if (delta.state.current === "interrupted") {
        finish(new Error(delta.error?.current || "Tải ảnh Flow bị gián đoạn"));
      }
    };
    chrome.downloads.onChanged.addListener(listener);
    // Fast downloads may finish before onChanged is registered.
    const inspect = () => chrome.downloads.search({id: downloadId}, items => {
      if (chrome.runtime.lastError) return finish(chromeError("Cannot inspect Flow download"));
      if (items?.[0]?.state === "complete") finish();
      else if (items?.[0]?.state === "interrupted") finish(new Error(items[0].error || "Flow download interrupted"));
      else {
        const item = items?.[0];
        if (item?.danger === "safe" && !item.filename && item.totalBytes > 0 &&
            item.bytesReceived >= item.totalBytes && Date.now() - startedAt >= 5000) {
          finish(new Error("Flow image received but browser has not assigned a save path; use page export"));
        }
      }
    });
    pollTimer = setInterval(inspect, 1000);
    inspect();
  });
}

async function downloadPipelineResults(task, results) {
  const safeTaskId = task.taskId.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 120);
  const output = [];
  for (let index = 0; index < results.length; index += 1) {
    const item = {...results[index]};
    let downloadId;
    // chrome.downloads cannot dereference a blob owned by the Flow renderer;
    // Python keeps a page-fetch fallback only for that uncommon result type.
    if (!/^https?:/i.test(item.url || "")) {
      output.push(item);
      continue;
    }
    try {
      downloadId = await chrome.downloads.download({
        url: item.url,
        filename: `FlowBatch/${safeTaskId}/${String(index + 1).padStart(2, "0")}.png`,
        conflictAction: "overwrite",
        saveAs: false
      });
      const downloaded = await waitForDownload(downloadId);
      item.downloadId = downloadId;
      item.downloadPath = downloaded.filename;
    } catch (error) {
      if (downloadId != null) await chrome.downloads.cancel(downloadId).catch(() => {});
      item.downloadError = String(error?.message || error);
    }
    output.push(item);
  }
  return output;
}

async function runFlowPipeline(task) {
  try {
    // pipelineStart is transported through a short Playwright connection.
    // Yield first so Python can detach before chrome.debugger owns input.
    await wait(800);
    await activateFlowTabForNative(task.tabId, task.runMode);
    if (task.cancelled) throw Object.assign(new Error("Đã dừng theo yêu cầu"), {code: "FLOW_PIPELINE_CANCELLED"});
    await updatePipelineTask(task, {state: "configuring"});
    let baseline;
    let submitResult;
    await withNativeSession(async () => {
      try {
        await attachDebugger(task.tabId);
        await command(task.tabId, "Emulation.setFocusEmulationEnabled", {enabled: true}).catch(() => {});
        await command(task.tabId, "Page.setWebLifecycleState", {state: "active"}).catch(() => {});
        await configureFlowSettings(task.tabId, task.settings);
        baseline = await pageSnapshot(task.tabId);
        if ((baseline.activeSourceWarnings || []).length) {
          throw Object.assign(new Error(baseline.activeSourceWarnings[0]), {
            code: "FLOW_ABNORMAL_ACTIVITY", retrySafe: false
          });
        }
        await updatePipelineTask(task, {state: "submitting", baseline});
        submitResult = await submitInNativeSession(task.tabId, task);
      } finally { await detachDebugger(task.tabId).catch(() => {}); }
    });
    await updatePipelineTask(task, {state: "generating", submitted: true, submitResult});
    await monitorFlowTask(task);
  } catch (error) {
    await updatePipelineTask(task, {
      state: task.cancelled ? "cancelled" : "error",
      code: error?.code || "FLOW_PIPELINE_FAILED",
      detail: String(error?.message || error || "Flow pipeline thất bại"),
      retrySafe: error?.retrySafe ?? !(task.submissionIntent || task.submitted)
    });
  }
}

async function monitorFlowTask(task) {
  const progress = {firstSeen: {}, readySince: null, errorSince: null, errorSignature: ""};
  const deadline = task.submittedAt + Math.max(60000, Math.min(420000, Number(task.timeoutMs || 300000)));
  const hardDeadline = deadline + 120000;
  let lastSnapshot = null;
  let snapshotFailures = 0;
  let lastReportAt = 0;
  try {
    // The page may have navigated after we already captured the image URLs.
    // Recover that download directly instead of losing a completed generation.
    if (task.pendingResults?.length && !task.cancelled) {
      const results = await downloadPipelineResults(task, task.pendingResults);
      await updatePipelineTask(task, {state: "done", results, pendingResults: [], detail: "Hoàn tất"});
      return;
    }
    while (Date.now() < deadline || (Date.now() < hardDeadline &&
        (lastSnapshot?.busy || lastSnapshot?.results?.some(item =>
          !(task.baseline?.resultKeys || []).includes(item.key))))) {
      if (Date.now() - lastReportAt >= 15000) { lastReportAt = Date.now(); void notifyPipelineTask(task); }
      if (task.cancelled) throw Object.assign(new Error("Đã dừng theo yêu cầu"), {code: "FLOW_PIPELINE_CANCELLED", retrySafe: false});
      let current;
      try { current = await pageSnapshot(task.tabId); snapshotFailures = 0; }
      catch (error) { if (++snapshotFailures >= 10) throw error; await wait(1200); continue; }
      lastSnapshot = current;
      const freshCardIds = [...new Set((current.results || [])
        .filter(item => !(task.baseline?.resultKeys || []).includes(item.key))
        .map(item => item.cardId).filter(Boolean))];
      if (freshCardIds.length && JSON.stringify(freshCardIds) !== task.boundCardSignature) {
        await chrome.tabs.sendMessage(task.tabId, {type:'FLOW_BIND_TASK',taskId:task.taskId,cardIds:freshCardIds});
        task.boundCardSignature = JSON.stringify(freshCardIds);
        task.boundCardIds = freshCardIds;
      }
      const outcome = inspectFlowProgress(task, current, progress);
      if (outcome.error) throw Object.assign(new Error(outcome.error), outcome);
      if (outcome.results) {
        await updatePipelineTask(task, {state: "downloading", pendingResults: outcome.results});
        const results = await downloadPipelineResults(task, outcome.results);
        await updatePipelineTask(task, {state: "done", results, pendingResults: [], detail: "Hoàn tất"});
        return;
      }
      await wait(1200);
    }
    throw Object.assign(new Error("Chưa rõ kết quả Generate; hãy kiểm tra Flow trước khi gửi lại"), {
      code: "FLOW_PIPELINE_TIMEOUT", retrySafe: false
    });
  } catch (error) {
    await updatePipelineTask(task, {
      state: task.cancelled ? "cancelled" : "error", code: error.code || "FLOW_MONITOR_INTERRUPTED",
      detail: String(error.message || error), retrySafe: error.retrySafe === true
    });
  }
}

async function restorePipelineTasks() {
  const stored = await chrome.storage.session.get(TASK_STORE_KEY);
  const records = stored[TASK_STORE_KEY] || [];
  for (const record of records) pipelineTasks.set(record.taskId, record);
  for (const task of pipelineTasks.values()) {
    if (["done", "error", "cancelled"].includes(task.state)) continue;
    if (task.submissionIntent || task.submitted) {
      await updatePipelineTask(task, {state: "recovering", submitted: true, retrySafe: false});
      // Recovery only harvests the existing result. It never retypes/clicks.
      void monitorFlowTask(task).catch(() => {});
    } else {
      await updatePipelineTask(task, {state: "error", code: "FLOW_WORKER_RESTARTED", retrySafe: true,
        detail: "Worker đã khởi động lại trước Generate; có thể thử lại an toàn"});
    }
  }
}

async function startPipelineTask(tabId, payload) {
  await taskStoreReady;
  const taskId = String(payload?.taskId || "");
  if (!taskId) return {ok: false, code: "FLOW_NATIVE_TASK_ID_REQUIRED", detail: "Thiếu mã nhiệm vụ Flow"};
  const existing = pipelineTasks.get(taskId);
  if (existing) return publicPipelineTask(existing);
  const busy = [...pipelineTasks.values()].find(task => task.tabId === tabId && !["done", "error", "cancelled"].includes(task.state));
  if (busy) return {ok: false, code: "FLOW_TAB_BUSY", detail: "Flow vẫn đang theo dõi nhiệm vụ trước", retrySafe: false};
  const prompt = String(payload?.prompt || "");
  if (!prompt.trim()) return {ok: false, code: "FLOW_EMPTY_PROMPT", detail: "Prompt trống"};
  const task = {
    taskId, tabId, prompt, baseline: payload.baseline || {},
    callbackToken: String(payload.callbackToken || ""),
    settings: payload.settings || {},
    expectedCount: payload.expectedCount || 1, timeoutMs: payload.timeoutMs || 300000,
    runMode: String(payload.runMode || "hidden_desktop"),
    state: "queued", submitted: false, results: [], createdAt: Date.now(), updatedAt: Date.now(),
    cancelled: false, retrySafe: true
  };
  pipelineTasks.set(taskId, task);
  await updatePipelineTask(task, {});
  void runFlowPipeline(task).catch(() => {});
  if (pipelineTasks.size > 300) {
    for (const [id, value] of pipelineTasks) {
      if (id !== taskId && ["done", "error", "cancelled"].includes(value.state)) {
        pipelineTasks.delete(id);
        if (pipelineTasks.size <= 250) break;
      }
    }
  }
  return publicPipelineTask(task);
}

taskStoreReady = restorePipelineTasks();
taskStoreReady.catch(() => {});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === "FLOW_NATIVE_PING") {
    sendResponse({ok: true, nativeBridge: "background.js", version: "1.5.1", pipelineOwner: "extension"});
    return false;
  }
  return false;
});

// Keep the MV3 worker and native session alive while inserting a large prompt.
// onMessage remains above for profiles whose content script has not reloaded.
chrome.runtime.onConnect.addListener(port => {
  if (port.name !== "FLOW_NATIVE_SESSION") return;
  port.onMessage.addListener(async message => {
    const requestId = String(message.requestId || "");
    if (message?.type === "FLOW_HEARTBEAT") return;
    try {
    if (message?.type === "FLOW_NATIVE_PING") {
      port.postMessage({requestId, result: {ok: true, nativeBridge: "background.js", version: "1.5.1", pipelineOwner: "extension"}});
      return;
    }
    if (message?.type === "FLOW_PIPELINE_START") {
      const tabId = port.sender?.tab?.id;
      const result = Number.isInteger(tabId)
        ? await startPipelineTask(tabId, message.payload || {})
        : {ok: false, code: "FLOW_NATIVE_NO_TAB", detail: "Không xác định được tab Flow"};
      port.postMessage({requestId, result});
      return;
    }
    if (message?.type === "FLOW_NATIVE_CLICK") {
      const tabId = port.sender?.tab?.id;
      Promise.resolve().then(async () => {
        if (!Number.isInteger(tabId)) throw new Error("Flow tab unavailable for option click");
        await attachDebugger(tabId);
        await mouseClick(tabId, message.payload?.point);
        return {ok: true};
      }).then(result => port.postMessage({requestId, result}), error =>
        port.postMessage({requestId, result: {
          ok: false, code: "FLOW_NATIVE_CLICK_FAILED", detail: String(error?.message || error)
        }}));
      return;
    }
    if (message?.type === "FLOW_NATIVE_ESCAPE") {
      const tabId = port.sender?.tab?.id;
      Promise.resolve().then(async () => {
        if (!Number.isInteger(tabId)) throw new Error("Flow tab unavailable");
        await attachDebugger(tabId);
        await keyEvent(tabId, "rawKeyDown", "Escape", "Escape", 27);
        await keyEvent(tabId, "keyUp", "Escape", "Escape", 27);
        return {ok: true};
      }).then(result => port.postMessage({requestId, result}), error =>
        port.postMessage({requestId, result: {ok: false, detail: String(error?.message || error)}}));
      return;
    }
    if (message?.type === "FLOW_PIPELINE_STATUS") {
      await taskStoreReady;
      const taskId = String(message.payload?.taskId || "");
      port.postMessage({requestId, result: publicPipelineTask(pipelineTasks.get(taskId))});
      return;
    }
    if (message?.type === "FLOW_PIPELINE_CANCEL") {
      await taskStoreReady;
      const taskId = String(message.payload?.taskId || "");
      const task = pipelineTasks.get(taskId);
      if (task) await updatePipelineTask(task, {cancelled: true});
      port.postMessage({requestId, result: task ? publicPipelineTask(task) : {
        ok: false, code: "FLOW_PIPELINE_NOT_FOUND", detail: "Không tìm thấy nhiệm vụ Flow"
      }});
      return;
    }
    } catch (error) {
      try { port.postMessage({requestId, result: {ok: false, code: "FLOW_WORKER_STATE_ERROR",
        detail: String(error.message || error), retrySafe: false}}); } catch {}
    }
  });
});

chrome.debugger.onDetach.addListener(source => {
  if (Number.isInteger(source?.tabId)) attachedTabs.delete(source.tabId);
});

chrome.tabs?.onRemoved?.addListener(tabId => attachedTabs.delete(tabId));
