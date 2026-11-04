/* 电商语音客服前端
 *
 * 链路：浏览器录音 → /api/voice（Whisper）→ 意图路由/工具/RAG → 回复 → 播报
 *
 * 异常处理约定（与 README「异常处理」一节对应）：
 *  1. 采集中断：麦克风轨道 ended/mute、MediaRecorder.onerror → 丢弃本次录音并提示
 *  2. 静音判定：AudioContext 实时算 dBFS，全程无声或有效语音过短 → 不上传，提示重说
 *  3. 超时：录音最长 30s 自动结束；每个请求带 AbortController 超时
 *  4. 识别错误：网络/5xx 自动重试 1 次，仍失败给「重试 / 改用文字」
 *  5. 播报打断：新提问或按住说话会先停播；可手动停止；云端 TTS 挂了降级浏览器语音
 */
(() => {
  const messagesEl = document.getElementById("messages");
  const statusEl = document.getElementById("status");
  const customerBadge = document.getElementById("customerBadge");
  const form = document.getElementById("composer");
  const textInput = document.getElementById("textInput");
  const sendBtn = document.getElementById("sendBtn");
  const micBtn = document.getElementById("micBtn");
  const muteToggle = document.getElementById("muteToggle");
  const stopSpeakBtn = document.getElementById("stopSpeakBtn");
  const recHint = document.getElementById("recHint");

  // ---- 可调参数 ----
  const BUILD = "2026-11-04.3"; // 改前端时同步更新，用来确认浏览器拿到的是新脚本
  const MAX_RECORD_MS = 30000;
  const MIN_VOICE_MS = 600;
  const SILENCE_DB = -50; // 低于此 dBFS 视为静音
  const SILENCE_AUTOSTOP_MS = 2500; // 说过话后又静音这么久 → 自动结束并发送
  const MIN_BLOB_BYTES = 200;
  const SESSION_TIMEOUT_MS = 15000;
  const CHAT_TIMEOUT_MS = 75000;
  const VOICE_TIMEOUT_MS = 90000;
  const TTS_TIMEOUT_MS = 10000; // 播报单独取，超时就换本地语音，不拖住回答

  let sessionId = null;
  let busy = false;

  // 录音状态
  let mediaRecorder = null;
  let mediaStream = null;
  let chunks = [];
  let stopReason = "manual";
  let audioCtx = null;
  let analyser = null;
  let rafId = null;
  let recordStartAt = 0;
  let voicedMs = 0;
  let lastFrameAt = 0;
  let silenceSince = 0;
  let hasVoice = false;
  let maxTimer = null;
  let lastConvertError = "";

  // 播报状态
  let currentAudio = null;
  let speaking = false;

  // 最后一次失败请求，供「重试」使用
  let lastFailed = null;

  class ApiError extends Error {
    constructor(message, status) {
      super(message);
      this.name = "ApiError";
      this.status = status || 0;
    }
    get retryable() {
      return this.status === 0 || this.status >= 500 || this.status === 408;
    }
  }

  function setStatus(text, kind = "") {
    statusEl.textContent = text || "";
    statusEl.className = "status" + (kind ? ` ${kind}` : "");
  }

  function setBusy(next) {
    busy = next;
    sendBtn.disabled = next;
    textInput.disabled = next;
    if (!mediaRecorder || mediaRecorder.state === "inactive") {
      micBtn.disabled = next;
    }
  }

  function setMicLabel(text, pressed) {
    micBtn.textContent = text;
    micBtn.setAttribute("aria-pressed", pressed ? "true" : "false");
  }

  function showRecHint(text) {
    if (!recHint) return;
    if (text) {
      recHint.textContent = text;
      recHint.hidden = false;
    } else {
      recHint.hidden = true;
    }
  }

  // ---------- 网络层：统一超时 ----------
  async function fetchWithTimeout(url, options = {}, timeoutMs = CHAT_TIMEOUT_MS) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options, signal: controller.signal });
    } catch (err) {
      if (err.name === "AbortError") {
        throw new ApiError(
          `请求超时（超过 ${Math.round(timeoutMs / 1000)} 秒），请重试或改用文字。`,
          408
        );
      }
      throw new ApiError("网络连接失败，请检查网络后重试。", 0);
    } finally {
      clearTimeout(timer);
    }
  }

  async function readJson(res) {
    return res.json().catch(() => ({}));
  }

  async function postJson(url, payload, timeoutMs = CHAT_TIMEOUT_MS) {
    const res = await fetchWithTimeout(
      url,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      timeoutMs
    );
    const data = await readJson(res);
    if (!res.ok) throw new ApiError(data.detail || `请求失败 (${res.status})`, res.status);
    return data;
  }

  /** 失败自动重试一次（只对可重试错误），仍失败则抛出。 */
  async function withRetry(fn, { attempts = 2, delayMs = 800 } = {}) {
    let lastErr;
    for (let i = 0; i < attempts; i += 1) {
      try {
        return await fn(i);
      } catch (err) {
        lastErr = err;
        const retryable = err instanceof ApiError ? err.retryable : false;
        if (!retryable || i === attempts - 1) break;
        setStatus(`连接不稳定，正在重试（${i + 2}/${attempts}）…`);
        await new Promise((r) => setTimeout(r, delayMs));
      }
    }
    throw lastErr;
  }

  // ---------- 消息气泡 ----------
  function appendBubble(role, text, meta) {
    const div = document.createElement("div");
    div.className = `bubble ${role}`;
    const roleLabel = role === "user" ? "你" : "客服";
    div.innerHTML = `<span class="role">${roleLabel}</span><div class="text"></div>${
      meta ? `<div class="meta">${meta}</div>` : ""
    }<div class="actions"></div>`;
    div.querySelector(".text").textContent = text;
    messagesEl.appendChild(div);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    return div;
  }

  function addBubbleActions(bubble, actions) {
    const bar = bubble.querySelector(".actions");
    if (!bar) return;
    bar.innerHTML = "";
    actions.forEach(({ label, onClick, primary }) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "bubble-action" + (primary ? " primary" : "");
      btn.textContent = label;
      btn.addEventListener("click", onClick);
      bar.appendChild(btn);
    });
  }

  function formatMeta(data) {
    const parts = [];
    if (data.intent) parts.push(`intent=${data.intent}`);
    if (data.action) parts.push(`action=${data.action}`);
    if (data.order_id) parts.push(`order=${data.order_id}`);
    if (data.trace_id) parts.push(`trace=${data.trace_id}`);
    return parts.join(" · ");
  }

  // ---------- 播报（云端 mp3 优先，失败降级浏览器本地语音） ----------
  function setSpeaking(next) {
    speaking = next;
    if (stopSpeakBtn) stopSpeakBtn.hidden = !next;
  }

  function stopSpeaking(reason = "manual") {
    if (currentAudio) {
      try {
        currentAudio.pause();
      } catch (_) {
        /* 音频可能已被回收 */
      }
      currentAudio = null;
    }
    if (window.speechSynthesis) {
      try {
        window.speechSynthesis.cancel();
      } catch (_) {
        /* 忽略 */
      }
    }
    if (speaking) {
      setSpeaking(false);
      setStatus(reason === "barge-in" ? "已停止播报，请说。" : "已停止播报。");
    }
  }

  function speakLocal(text) {
    if (!window.speechSynthesis) return false;
    try {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = "zh-CN";
      utter.rate = 1.0;
      utter.onend = () => {
        setSpeaking(false);
        setStatus("就绪");
      };
      utter.onerror = () => {
        setSpeaking(false);
        setStatus("本地语音播报不可用，请看文字。", "error");
      };
      window.speechSynthesis.speak(utter);
      setSpeaking(true);
      setStatus("播报中…（可点「停止播报」或直接按住说话打断）");
      return true;
    } catch (_) {
      return false;
    }
  }

  function playAudioBase64(b64, mime) {
    if (!b64) return Promise.resolve(false);
    const src = `data:${mime || "audio/mpeg"};base64,${b64}`;
    currentAudio = new Audio(src);
    setSpeaking(true);
    setStatus("播报中…（可点「停止播报」或直接按住说话打断）");
    return currentAudio
      .play()
      .then(() => true)
      .catch(() => {
        // 自动播放被拦截或解码失败 → 交由上层降级
        setSpeaking(false);
        return false;
      });
  }

  async function speakAnswer(data, force = false) {
    if (muteToggle.checked && !force) {
      setStatus("就绪");
      return;
    }
    // 文字已经显示，播报单独取：服务端 TTS 慢/不可用都不影响回答速度
    let ok = false;
    try {
      const tts = await postJson("/api/tts", { text: data.answer }, TTS_TIMEOUT_MS);
      ok = await playAudioBase64(tts.audio_base64, tts.audio_mime);
      if (ok && currentAudio) {
        currentAudio.onended = () => {
          setSpeaking(false);
          setStatus("就绪");
        };
        currentAudio.onerror = () => {
          setSpeaking(false);
          setStatus("播报中断，已保留文字内容。", "error");
        };
      }
    } catch (err) {
      // 503（TTS 不可用）/ 超时 / 网络失败 → 落到本地语音
      ok = false;
    }
    if (!ok) {
      const local = speakLocal(data.answer);
      if (!local) setStatus("播报不可用，请看文字回复。");
    }
  }

  // ---------- 会话 ----------
  async function ensureSession() {
    const data = await withRetry(() => postJson("/api/session", {}, SESSION_TIMEOUT_MS), {
      attempts: 2,
    });
    sessionId = data.session_id;
    customerBadge.textContent = `账号 ${data.customer_id}`;
    appendBubble("bot", data.greeting);
    setStatus("可以说或打字提问。按住「按住说话」录音，松开后发送。");
  }

  // ---------- 一轮对话 ----------
  function clearFailed() {
    lastFailed = null;
  }

  function handleTurnSuccess(data, transcript) {
    clearFailed();
    if (transcript !== undefined && transcript !== null) {
      appendBubble("user", transcript || "（未识别到文字）");
    }
    const bubble = appendBubble("bot", data.answer, formatMeta(data));
    addBubbleActions(bubble, [{ label: "重播", onClick: () => speakAnswer(data, true) }]);
    speakAnswer(data);
  }

  function handleTurnError(err, attempt) {
    let message = err.message || String(err);
    // 这条报错说明送上来的还是 webm：前端转码没生效，补齐可诊断的线索
    if (/EBML|webm duration/i.test(message)) {
      message += lastConvertError
        ? `（前端转 WAV 失败：${lastConvertError}）`
        : "（前端没能转码，浏览器可能仍在跑旧脚本，请按 Ctrl+Shift+R 强制刷新）";
    }
    const bubble = appendBubble("bot", `${message}\n你可以重试，或直接打字继续。`, "");
    setStatus(message, "error");
    lastFailed = attempt;
    addBubbleActions(bubble, [
      {
        label: "重试",
        primary: true,
        onClick: () => {
          if (!lastFailed) return;
          bubble.remove();
          runAttempt(lastFailed);
        },
      },
      { label: "改用文字", onClick: () => textInput.focus() },
    ]);
  }

  // 浏览器录出来的是 webm/opus，部分 whisper 实现解不出 webm 的时长字段
  // （报 "webm duration parsing requires full EBML parser" 直接 500）。
  // 这里在浏览器解码并重采样成 16k 单声道 PCM WAV 再上传：
  // 不依赖服务端装 ffprobe，体积也可控（30s 约 960KB）。
  async function toWavBlob(blob) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    lastConvertError = "";
    if (!Ctx) {
      lastConvertError = "浏览器不支持 AudioContext";
      return null;
    }
    const ctx = new Ctx();
    try {
      let decoded;
      try {
        decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
      } catch (err) {
        lastConvertError = `解码失败(${(err && err.name) || err})`;
        return null;
      }

      let pcm;
      let rate = 16000;
      try {
        const frames = Math.max(1, Math.ceil(decoded.duration * rate));
        const offline = new OfflineAudioContext(1, frames, rate);
        const source = offline.createBufferSource();
        source.buffer = decoded;
        source.connect(offline.destination);
        source.start();
        pcm = (await offline.startRendering()).getChannelData(0);
      } catch (err) {
        // 个别浏览器不接受 16k 目标采样率：退回按原始采样率编码，仍是合法 WAV
        rate = decoded.sampleRate || 48000;
        pcm = decoded.getChannelData(0);
        lastConvertError = `重采样失败，已改用原始采样率 ${rate}`;
      }

      const buffer = new ArrayBuffer(44 + pcm.length * 2);
      const view = new DataView(buffer);
      const writeStr = (offset, s) => {
        for (let i = 0; i < s.length; i += 1) view.setUint8(offset + i, s.charCodeAt(i));
      };
      writeStr(0, "RIFF");
      view.setUint32(4, 36 + pcm.length * 2, true);
      writeStr(8, "WAVE");
      writeStr(12, "fmt ");
      view.setUint32(16, 16, true);
      view.setUint16(20, 1, true); // PCM
      view.setUint16(22, 1, true); // 单声道
      view.setUint32(24, rate, true);
      view.setUint32(28, rate * 2, true);
      view.setUint16(32, 2, true);
      view.setUint16(34, 16, true);
      writeStr(36, "data");
      view.setUint32(40, pcm.length * 2, true);
      let offset = 44;
      for (let i = 0; i < pcm.length; i += 1, offset += 2) {
        const s = Math.max(-1, Math.min(1, pcm[i]));
        view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      }
      return new Blob([view], { type: "audio/wav" });
    } catch (err) {
      lastConvertError = `编码失败(${(err && err.name) || err})`;
      return null;
    } finally {
      try {
        ctx.close();
      } catch (_) {
        /* 忽略 */
      }
    }
  }

  async function uploadVoice(blob) {
    const formData = new FormData();
    formData.append("session_id", sessionId);
    // 播报改由 /api/tts 单独取，这里不让服务端合成，避免拖慢转写与回答
    formData.append("speak", "false");
    const type = blob.type || "audio/webm";
    const ext = type.includes("wav") ? "wav" : type.includes("mp4") ? "mp4" : "webm";
    formData.append("audio", blob, `recording.${ext}`);
    const res = await fetchWithTimeout(
      "/api/voice",
      { method: "POST", body: formData },
      VOICE_TIMEOUT_MS
    );
    const data = await readJson(res);
    if (!res.ok) {
      throw new ApiError(data.detail || `语音请求失败 (${res.status})`, res.status);
    }
    return data;
  }

  async function runAttempt(attempt) {
    if (busy) return;
    if (!sessionId) {
      setStatus("会话已失效，正在重新连接…");
      try {
        await ensureSession();
      } catch (err) {
        setStatus(err.message || "重新连接失败。", "error");
        return;
      }
    }
    stopSpeaking("new-turn");
    setBusy(true);
    try {
      if (attempt.kind === "text") {
        setStatus("回答中…");
        const data = await withRetry(() =>
          postJson("/api/chat", {
            session_id: sessionId,
            text: attempt.text,
            speak: false,
          })
        );
        handleTurnSuccess(data);
      } else {
        setStatus("识别中…");
        const data = await withRetry(() => uploadVoice(attempt.blob));
        handleTurnSuccess(data, data.transcript);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        // 会话过期：重建后自动重放一次，避免用户手动刷新页面
        sessionId = null;
        try {
          await ensureSession();
          const data =
            attempt.kind === "text"
              ? await postJson("/api/chat", {
                  session_id: sessionId,
                  text: attempt.text,
                  speak: false,
                })
              : await uploadVoice(attempt.blob);
          handleTurnSuccess(data, attempt.kind === "voice" ? data.transcript : undefined);
          return;
        } catch (retryErr) {
          handleTurnError(retryErr, attempt);
          return;
        }
      }
      handleTurnError(err, attempt);
    } finally {
      setBusy(false);
      textInput.focus();
    }
  }

  function sendText(text) {
    const trimmed = (text || "").trim();
    if (!sessionId || busy || !trimmed) return;
    appendBubble("user", trimmed);
    textInput.value = "";
    runAttempt({ kind: "text", text: trimmed });
  }

  // ---------- 录音：采集 + 静音检测 + 超时 ----------
  function pickMimeType() {
    const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"];
    for (const type of candidates) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported(type)) {
        return type;
      }
    }
    return "";
  }

  function cleanupRecording() {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
    if (maxTimer) {
      clearTimeout(maxTimer);
      maxTimer = null;
    }
    if (mediaStream) {
      mediaStream.getTracks().forEach((t) => {
        t.onended = null;
        t.onmute = null;
        try {
          t.stop();
        } catch (_) {
          /* 忽略 */
        }
      });
      mediaStream = null;
    }
    if (audioCtx) {
      try {
        audioCtx.close();
      } catch (_) {
        /* 忽略 */
      }
      audioCtx = null;
    }
    analyser = null;
    showRecHint("");
  }

  async function setupAnalyser() {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return; // 无 AudioContext 时退化为「不做静音检测」，不阻塞录音
    audioCtx = new Ctx();
    if (audioCtx.state === "suspended") await audioCtx.resume();
    const source = audioCtx.createMediaStreamSource(mediaStream);
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
  }

  function monitorLevel() {
    if (!analyser) return;
    const buf = new Float32Array(analyser.fftSize);
    const loop = () => {
      if (!analyser) return;
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i += 1) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      const db = 20 * Math.log10(rms + 1e-8);
      const now = performance.now();
      const dt = lastFrameAt ? now - lastFrameAt : 0;
      lastFrameAt = now;

      if (db > SILENCE_DB) {
        hasVoice = true;
        voicedMs += dt;
        silenceSince = 0;
      } else if (hasVoice) {
        if (!silenceSince) silenceSince = now;
        // 说过话之后长时间没声 → 认为用户说完了，自动结束并发送
        if (now - silenceSince > SILENCE_AUTOSTOP_MS) {
          setStatus("检测到静音，已自动结束录音。");
          stopRecording("silence");
          return;
        }
      }
      rafId = requestAnimationFrame(loop);
    };
    rafId = requestAnimationFrame(loop);
  }

  async function startRecording() {
    if (busy || (mediaRecorder && mediaRecorder.state === "recording")) return;
    // 用户开口即打断上一轮播报（barge-in）
    stopSpeaking("barge-in");
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setStatus("当前浏览器不支持麦克风录音，请用文字，或换 Chrome / Edge。", "error");
      return;
    }
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      const denied =
        err && (err.name === "NotAllowedError" || err.name === "SecurityError");
      setStatus(
        denied
          ? "麦克风权限被拒绝：请在地址栏允许麦克风，或直接打字提问。"
          : "无法打开麦克风（可能被占用），请检查设备或改用文字。",
        "error"
      );
      cleanupRecording();
      return;
    }

    // 采集中断：设备被拔掉 / 权限被系统收回时，浏览器会触发 ended / mute
    const track = mediaStream.getAudioTracks()[0];
    if (track) {
      track.onended = () => {
        if (mediaRecorder && mediaRecorder.state === "recording") {
          stopReason = "interrupted";
          stopRecording("interrupted");
        }
      };
      track.onmute = () => {
        if (mediaRecorder && mediaRecorder.state === "recording") {
          stopReason = "interrupted";
          stopRecording("interrupted");
        }
      };
    }

    const mimeType = pickMimeType();
    chunks = [];
    stopReason = "manual";
    hasVoice = false;
    voicedMs = 0;
    silenceSince = 0;
    lastFrameAt = 0;
    recordStartAt = performance.now();

    try {
      mediaRecorder = mimeType
        ? new MediaRecorder(mediaStream, { mimeType })
        : new MediaRecorder(mediaStream);
    } catch (err) {
      setStatus("浏览器不支持当前录音格式，请改用文字。", "error");
      cleanupRecording();
      return;
    }

    mediaRecorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) chunks.push(ev.data);
    };
    mediaRecorder.onerror = () => {
      setStatus("录音设备出错，本次录音已丢弃，请重试或改用文字。", "error");
      stopReason = "interrupted";
      cleanupRecording();
      setMicLabel("按住说话", false);
    };
    mediaRecorder.onstop = async () => {
      setMicLabel("按住说话", false);
      const type = (mediaRecorder && mediaRecorder.mimeType) || "audio/webm";
      const blob = new Blob(chunks, { type });
      const reason = stopReason;
      const durationMs = performance.now() - recordStartAt;
      chunks = [];
      cleanupRecording();

      if (reason === "interrupted") {
        setStatus(
          "录音被中断（麦克风断开或权限被收回），本次录音已丢弃，请重试。",
          "error"
        );
        return;
      }
      if (!hasVoice || voicedMs < MIN_VOICE_MS) {
        setStatus(
          durationMs < MIN_VOICE_MS
            ? "录音太短，请按住多说一会儿。"
            : "没听到说话声（可能麦克风静音），请靠近麦克风再说一次，或直接打字。",
          "error"
        );
        return;
      }
      if (blob.size < MIN_BLOB_BYTES) {
        setStatus("录音数据为空，请重试或改用文字。", "error");
        return;
      }
      // 先转 WAV：网关的 whisper 对 webm 会直接 500，WAV 才是稳的
      let payload = blob;
      const wav = await toWavBlob(blob);
      if (wav && wav.size >= MIN_BLOB_BYTES) {
        payload = wav;
      } else if (!wav) {
        console.warn("音频转 WAV 失败，回退上传原始录音", blob.type, blob.size);
      }
      await runAttempt({ kind: "voice", blob: payload });
    };

    try {
      await setupAnalyser();
      mediaRecorder.start();
    } catch (err) {
      setStatus("启动录音失败，请重试或改用文字。", "error");
      cleanupRecording();
      return;
    }

    setMicLabel("松开发送", true);
    showRecHint("● 录音中 00:00 / 00:30");
    setStatus("录音中…松开按钮结束，最长 30 秒。", "recording");
    monitorLevel();

    const tickTimer = setInterval(() => {
      if (!mediaRecorder || mediaRecorder.state !== "recording") return;
      const sec = Math.floor((performance.now() - recordStartAt) / 1000);
      showRecHint(`● 录音中 00:${String(sec).padStart(2, "0")} / 00:30`);
    }, 500);
    // 录音上限：到点自动结束，避免一次录几分钟再上传失败
    maxTimer = setTimeout(() => {
      if (mediaRecorder && mediaRecorder.state === "recording") {
        setStatus("已达单次录音上限 30 秒，自动发送。");
        stopRecording("timeout");
      }
    }, MAX_RECORD_MS);
    mediaRecorder.addEventListener("stop", () => clearInterval(tickTimer), { once: true });
  }

  function stopRecording(reason = "manual") {
    if (!mediaRecorder || mediaRecorder.state !== "recording") return;
    stopReason = reason;
    try {
      mediaRecorder.stop();
    } catch (_) {
      /* 已停止 */
    }
  }

  // ---------- 事件绑定 ----------
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    sendText(textInput.value);
  });

  micBtn.addEventListener("mousedown", (ev) => {
    ev.preventDefault();
    startRecording();
  });
  micBtn.addEventListener("mouseup", (ev) => {
    ev.preventDefault();
    stopRecording("manual");
  });
  micBtn.addEventListener("mouseleave", () => {
    if (mediaRecorder && mediaRecorder.state === "recording") stopRecording("manual");
  });
  micBtn.addEventListener(
    "touchstart",
    (ev) => {
      ev.preventDefault();
      startRecording();
    },
    { passive: false }
  );
  micBtn.addEventListener("touchend", (ev) => {
    ev.preventDefault();
    stopRecording("manual");
  });
  micBtn.addEventListener("touchcancel", () => stopRecording("manual"));
  // 键盘可达性
  micBtn.addEventListener("keydown", (ev) => {
    if (ev.code === "Space" && !ev.repeat) {
      ev.preventDefault();
      startRecording();
    }
  });
  micBtn.addEventListener("keyup", (ev) => {
    if (ev.code === "Space") {
      ev.preventDefault();
      stopRecording("manual");
    }
  });

  if (stopSpeakBtn) {
    stopSpeakBtn.addEventListener("click", () => stopSpeaking("manual"));
  }
  // 开始打字即打断当前播报
  textInput.addEventListener("focus", () => {
    if (speaking) stopSpeaking("new-turn");
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && mediaRecorder && mediaRecorder.state === "recording") {
      stopRecording("manual");
    }
  });

  console.info(`[voice-commerce] app.js build ${BUILD}`);
  const buildBadge = document.getElementById("buildBadge");
  if (buildBadge) buildBadge.textContent = `构建 ${BUILD}`;

  ensureSession().catch((err) => {
    setStatus(err.message || String(err), "error");
  });
})();
