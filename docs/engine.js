// EstateReels browser engine: turns photos into a vertical 9:16 MP4 entirely on the
// user's device (canvas + WebCodecs + mp4-muxer). No server, no AI, nothing uploaded.
"use strict";

const Reel = (() => {
  const QUALITY = { fullhd: [1080, 1920, 10e6], hd: [720, 1280, 5e6] };
  const SUPER = 1.25;
  const FONT = '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';

  const ease = (t) => 0.5 - 0.5 * Math.cos(Math.PI * Math.max(0, Math.min(1, t)));
  const fade = (t, a, b, fin = 0.5, fout = 0.5) => {
    if (t < a || t > b) return 0;
    const x = fin > 0 ? Math.min(1, (t - a) / fin) : 1;
    const y = fout > 0 ? Math.min(1, (b - t) / fout) : 1;
    return Math.max(0, Math.min(x, y));
  };

  function resolveAuto(shots, W, H) {
    const out = [];
    let side = 0;
    shots.forEach((s, i) => {
      let m = s.motion || "auto";
      if (m === "auto") {
        const aspect = s.bitmap.width / s.bitmap.height;
        if (aspect > (W / H) * 1.35) {
          m = side++ % 2 ? "pan_left" : "pan_right";
        } else {
          const prev = out[i - 1] || "";
          m = prev === "push_in" ? "pull_out" : "push_in";
          if ((prev === "push_in" || prev === "pull_out") && out.length % 3 === 2) {
            m = side++ % 2 ? "push_in_left" : "push_in_right";
          }
        }
      }
      out.push(m);
    });
    return out;
  }

  function makeCanvas(w, h) {
    if (typeof OffscreenCanvas !== "undefined") return new OffscreenCanvas(w, h);
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    return c;
  }

  // Soft blurred, darkened copy of the photo that fills the whole frame.
  // Built by downscaling then upscaling in steps: works in every browser (no ctx.filter).
  function blurredBackdrop(bitmap, W, H) {
    const cover = Math.max(W / bitmap.width, H / bitmap.height) * 1.08;
    const steps = [24, 6, 1];
    let src = null;
    for (const div of steps) {
      const w = Math.max(2, Math.round(W / div)), h = Math.max(2, Math.round(H / div));
      const c = makeCanvas(w, h);
      const x = c.getContext("2d");
      x.imageSmoothingEnabled = true;
      x.imageSmoothingQuality = "high";
      if (!src) {
        const k = cover / div;
        x.drawImage(bitmap, (w - bitmap.width * k) / 2, (h - bitmap.height * k) / 2, bitmap.width * k, bitmap.height * k);
      } else {
        x.drawImage(src, 0, 0, w, h);
      }
      src = c;
    }
    const x = src.getContext("2d");
    x.fillStyle = "rgba(0,0,0,.38)";
    x.fillRect(0, 0, W, H);
    return src;
  }

  // "fit": the whole photo is always visible over a blurred backdrop (nothing cropped).
  async function makeFitPlate(bitmap, motion, W, H) {
    const fit = Math.min(W / bitmap.width, H / bitmap.height);
    const fw = bitmap.width * fit, fh = bitmap.height * fit;
    const img = await createImageBitmap(bitmap, {
      resizeWidth: Math.max(1, Math.round(fw)), resizeHeight: Math.max(1, Math.round(fh)), resizeQuality: "high",
    });
    const bg = blurredBackdrop(bitmap, W, H);
    const roomX = (sc) => Math.max(0, (W - fw * sc) / 2);
    const roomY = (sc) => Math.min(Math.max(0, (H - fh * sc) / 2), H * 0.05);
    let a, b; // [scale, dx, dy]
    switch (motion) {
      case "push_in": a = [0.9, 0, 0]; b = [1, 0, 0]; break;
      case "pull_out": a = [1, 0, 0]; b = [0.9, 0, 0]; break;
      case "pan_left": a = [0.92, -roomX(0.92), 0]; b = [0.94, roomX(0.94), 0]; break;
      case "pan_right": a = [0.92, roomX(0.92), 0]; b = [0.94, -roomX(0.94), 0]; break;
      case "tilt_up": a = [0.94, 0, -roomY(0.94)]; b = [0.96, 0, roomY(0.96)]; break;
      case "tilt_down": a = [0.94, 0, roomY(0.94)]; b = [0.96, 0, -roomY(0.96)]; break;
      case "push_in_left": a = [0.9, roomX(0.9), 0]; b = [1, 0, 0]; break;
      case "push_in_right": a = [0.9, -roomX(0.9), 0]; b = [1, 0, 0]; break;
      default: a = b = [1, 0, 0];
    }
    return {
      img,
      draw(ctx, t) {
        const e = ease(t);
        const sc = a[0] + (b[0] - a[0]) * e;
        const bs = 1 + 0.04 * e; // backdrop breathes slightly
        ctx.drawImage(bg, (W - W * bs) / 2, (H - H * bs) / 2, W * bs, H * bs);
        const w = fw * sc, h = fh * sc;
        const dx = a[1] + (b[1] - a[1]) * e, dy = a[2] + (b[2] - a[2]) * e;
        ctx.drawImage(img, (W - w) / 2 + dx, (H - h) / 2 + dy, w, h);
      },
      close() { img.close(); },
    };
  }

  // "fill": the photo covers the whole frame (edges are cropped).
  async function makePlate(bitmap, motion, W, H, framing = "fit") {
    if (framing !== "fill") return makeFitPlate(bitmap, motion, W, H);
    const cover = Math.max(W / bitmap.width, H / bitmap.height);
    const bw = bitmap.width * cover, bh = bitmap.height * cover;
    const img = await createImageBitmap(bitmap, {
      resizeWidth: Math.max(1, Math.round(bw * SUPER)),
      resizeHeight: Math.max(1, Math.round(bh * SUPER)),
      resizeQuality: "high",
    });
    const cx = bw / 2, cy = bh / 2;
    const clamp = (z, x, y) => {
      const vw = W / z, vh = H / z;
      return [z, Math.min(Math.max(x, vw / 2), bw - vw / 2), Math.min(Math.max(y, vh / 2), bh - vh / 2)];
    };
    let a, b;
    switch (motion) {
      case "push_in": a = clamp(1, cx, cy); b = clamp(1.16, cx, cy); break;
      case "pull_out": a = clamp(1.16, cx, cy); b = clamp(1, cx, cy); break;
      case "pan_left": case "pan_right": {
        const z = 1.06, vw = W / z;
        const travel = Math.min(bw - vw, vw * 0.45);
        let x0 = cx - travel / 2, x1 = cx + travel / 2;
        if (motion === "pan_left") [x0, x1] = [x1, x0];
        a = clamp(z, x0, cy); b = clamp(z, x1, cy); break;
      }
      case "tilt_up": case "tilt_down": {
        const z = 1.1, vh = H / z;
        const travel = Math.min(bh - vh, vh * 0.35);
        let y0 = cy + travel / 2, y1 = cy - travel / 2;
        if (motion === "tilt_down") [y0, y1] = [y1, y0];
        a = clamp(z, cx, y0); b = clamp(z, cx, y1); break;
      }
      case "push_in_left": case "push_in_right": {
        const d = W * 0.06 * (motion === "push_in_left" ? -1 : 1);
        a = clamp(1.02, cx - d, cy); b = clamp(1.18, cx + d, cy); break;
      }
      default: a = b = clamp(1, cx, cy);
    }
    return {
      img,
      draw(ctx, t) {
        const e = ease(t);
        const z = a[0] * Math.pow(b[0] / a[0], e);
        const x = a[1] + (b[1] - a[1]) * e;
        const y = a[2] + (b[2] - a[2]) * e;
        const k = z / SUPER;
        ctx.setTransform(k, 0, 0, k, W / 2 - x * z, H / 2 - y * z);
        ctx.drawImage(img, 0, 0);
        ctx.setTransform(1, 0, 0, 1, 0, 0);
      },
      close() { img.close(); },
    };
  }

  // ---------------------------------------------------------------- text
  function wrap(ctx, text, maxW) {
    const lines = [];
    for (const para of String(text).split("\n")) {
      let cur = "";
      for (const word of para.split(/\s+/).filter(Boolean)) {
        const trial = cur ? cur + " " + word : word;
        if (ctx.measureText(trial).width <= maxW || !cur) cur = trial;
        else { lines.push(cur); cur = word; }
      }
      lines.push(cur);
    }
    return lines;
  }

  function shadowText(ctx, u) {
    ctx.shadowColor = "rgba(0,0,0,.55)";
    ctx.shadowBlur = 14 * u;
    ctx.shadowOffsetY = 2 * u;
    ctx.fillStyle = "#fff";
  }

  function gradient(ctx, W, H, top, strength, frac) {
    const h = H * frac;
    const y0 = top ? 0 : H - h;
    const g = ctx.createLinearGradient(0, top ? h : y0, 0, top ? 0 : H);
    g.addColorStop(0, "rgba(0,0,0,0)");
    g.addColorStop(0.55, `rgba(0,0,0,${(strength * 0.35).toFixed(3)})`);
    g.addColorStop(1, `rgba(0,0,0,${strength})`);
    ctx.fillStyle = g;
    ctx.fillRect(0, y0, W, h);
  }

  function drawLowerThird(ctx, W, H, big, small) {
    const u = W / 1080, margin = 72 * u;
    ctx.font = `700 ${72 * u}px ${FONT}`;
    const bl = big ? wrap(ctx, big, W - 2 * margin) : [];
    ctx.font = `400 ${40 * u}px ${FONT}`;
    const sl = small ? wrap(ctx, small, W - 2 * margin) : [];
    const lhB = 84 * u, lhS = 52 * u, gap = bl.length && sl.length ? 16 * u : 0;
    let y = H - 260 * u - (bl.length * lhB + gap + sl.length * lhS);
    gradient(ctx, W, H, false, 0.75, 0.42);
    ctx.save(); shadowText(ctx, u); ctx.textBaseline = "top";
    ctx.font = `700 ${72 * u}px ${FONT}`;
    for (const l of bl) { ctx.fillText(l, margin, y); y += lhB; }
    y += gap;
    ctx.font = `400 ${40 * u}px ${FONT}`;
    for (const l of sl) { ctx.fillText(l, margin, y); y += lhS; }
    ctx.restore();
  }

  function drawCaption(ctx, W, H, text) {
    const u = W / 1080, margin = 72 * u, y = 170 * u;
    gradient(ctx, W, H, true, 0.47, 0.25);
    ctx.save(); shadowText(ctx, u); ctx.textBaseline = "top";
    ctx.font = `700 ${46 * u}px ${FONT}`;
    ctx.fillText(text.toUpperCase(), margin, y);
    ctx.fillRect(margin, y - 26 * u, 64 * u, 6 * u);
    ctx.restore();
  }

  function drawOutro(ctx, W, H, big, small) {
    const u = W / 1080, margin = 90 * u;
    ctx.fillStyle = "rgba(0,0,0,.59)";
    ctx.fillRect(0, 0, W, H);
    ctx.font = `700 ${80 * u}px ${FONT}`;
    const bl = big ? wrap(ctx, big, W - 2 * margin) : [];
    ctx.font = `400 ${44 * u}px ${FONT}`;
    const sl = small ? wrap(ctx, small, W - 2 * margin) : [];
    const lhB = 94 * u, lhS = 60 * u, gap = bl.length && sl.length ? 36 * u : 0;
    let y = (H - (bl.length * lhB + sl.length * lhS + gap)) / 2;
    ctx.save(); shadowText(ctx, u); ctx.textBaseline = "top"; ctx.textAlign = "center";
    ctx.font = `700 ${80 * u}px ${FONT}`;
    for (const l of bl) { ctx.fillText(l, W / 2, y); y += lhB; }
    if (gap) { ctx.fillRect(W / 2 - 45 * u, y + gap / 2 - 2 * u, 90 * u, 4 * u); y += gap; }
    ctx.font = `400 ${44 * u}px ${FONT}`;
    for (const l of sl) { ctx.fillText(l, W / 2, y); y += lhS; }
    ctx.restore();
  }

  // ------------------------------------------------------------ timeline
  async function build(opts) {
    const [W, H] = QUALITY[opts.quality] || QUALITY.fullhd;
    const shots = opts.shots;
    const n = shots.length;
    if (!n) throw new Error("Добавьте хотя бы одно фото");
    const total = Math.max(3, Math.min(+opts.duration || 14, 120));
    let T = n > 1 ? Math.max(0, Math.min(+opts.transition || 0, 1.5)) : 0;
    const weights = shots.map((s) => Math.max(0.2, s.weight || 1));
    const wsum = weights.reduce((a, b) => a + b, 0);
    let lengths = weights.map((w) => ((total + (n - 1) * T) * w) / wsum);
    if (Math.min(...lengths) < T * 2 + 0.3) {
      T = Math.max(0, Math.min(...lengths) / 2 - 0.15);
      lengths = weights.map((w) => ((total + (n - 1) * T) * w) / wsum);
    }
    const starts = [];
    let acc = 0;
    for (const L of lengths) { starts.push(acc); acc += L - T; }

    const framing = opts.framing === "fill" ? "fill" : "fit";
    const motions = framing === "fill" ? resolveAuto(shots, W, H) : shots.map((s, i) => (s.motion && s.motion !== "auto" ? s.motion : ["push_in", "pan_right", "pull_out", "push_in_left", "pan_left", "push_in_right"][i % 6]));
    const plates = [];
    for (let i = 0; i < n; i++) plates.push(await makePlate(shots[i].bitmap, motions[i], W, H, framing));
    const scratch = makeCanvas(W, H);
    const sctx = scratch.getContext("2d", { alpha: false });
    sctx.imageSmoothingQuality = "high";

    const overlays = [];
    shots.forEach((s, i) => {
      const cap = (s.caption || "").trim();
      if (!cap) return;
      const a = starts[i] + (i ? T : 0) + 0.2, b = starts[i] + lengths[i] - T - 0.1;
      if (b - a > 0.8) overlays.push({ a, b, fin: 0.4, fout: 0.4, draw: (c) => drawCaption(c, W, H, cap) });
    });
    const hasOutro = !!(opts.outroTitle || opts.outroSubtitle);
    let outroLen = 0;
    if (hasOutro) {
      outroLen = Math.min(3, total * 0.25);
      overlays.push({ a: total - outroLen, b: total + 1, fin: 0.6, fout: 0, draw: (c) => drawOutro(c, W, H, opts.outroTitle, opts.outroSubtitle) });
    }
    if (opts.title || opts.subtitle) {
      let end = n > 1 ? Math.min(lengths[0] + lengths[1] - T, total - outroLen) : total - outroLen;
      end = Math.max(end, Math.min(3.5, total - outroLen));
      overlays.unshift({ a: 0.3, b: end, fin: 0.6, fout: 0.5, draw: (c) => drawLowerThird(c, W, H, opts.title, opts.subtitle) });
    }

    function drawFrame(ctx, t) {
      ctx.fillStyle = "#000";
      ctx.fillRect(0, 0, W, H);
      const active = [];
      for (let i = 0; i < n; i++) if (starts[i] <= t && t < starts[i] + lengths[i]) active.push(i);
      if (!active.length) active.push(n - 1);
      const i = active[0];
      plates[i].draw(ctx, (t - starts[i]) / lengths[i]);
      if (active.length > 1) {
        const j = active[1];
        // draw the incoming shot off-screen, then blend it as one layer
        sctx.fillStyle = "#000";
        sctx.fillRect(0, 0, W, H);
        plates[j].draw(sctx, (t - starts[j]) / lengths[j]);
        ctx.globalAlpha = T > 0 ? ease((t - starts[j]) / T) : 1;
        ctx.drawImage(scratch, 0, 0);
        ctx.globalAlpha = 1;
      }
      for (const o of overlays) {
        const al = fade(t, o.a, o.b, o.fin, o.fout);
        if (al <= 0) continue;
        ctx.save(); ctx.globalAlpha = al; o.draw(ctx); ctx.restore();
      }
      let edge = Math.min(t / 0.35, 1);
      if (!hasOutro) edge = Math.min(edge, (total - t) / 0.35);
      if (edge < 1) {
        ctx.fillStyle = `rgba(0,0,0,${(1 - Math.max(0, edge)).toFixed(3)})`;
        ctx.fillRect(0, 0, W, H);
      }
    }
    return { W, H, total, drawFrame, close: () => plates.forEach((p) => p.close()) };
  }

  // --------------------------------------------------------------- audio
  async function prepareAudio(file, total, volume, sampleRate = 48000) {
    if (!file) return null;
    const raw = await file.arrayBuffer();
    const decoded = await new OfflineAudioContext(2, 1, sampleRate).decodeAudioData(raw);
    const ctx = new OfflineAudioContext(2, Math.ceil(total * sampleRate), sampleRate);
    const src = ctx.createBufferSource();
    src.buffer = decoded;
    src.loop = true;
    const g = ctx.createGain();
    const v = Math.max(0, Math.min(volume ?? 0.8, 1.5));
    g.gain.setValueAtTime(0, 0);
    g.gain.linearRampToValueAtTime(v, 0.4);
    g.gain.setValueAtTime(v, Math.max(0.4, total - 2));
    g.gain.linearRampToValueAtTime(0, total);
    src.connect(g).connect(ctx.destination);
    src.start();
    return ctx.startRendering();
  }

  async function pickVideoConfig(W, H, bitrate, fps) {
    if (typeof VideoEncoder === "undefined") return null;
    for (const codec of ["avc1.640033", "avc1.640032", "avc1.4d0033", "avc1.42e033", "avc1.42003e"]) {
      for (const hw of ["prefer-hardware", "no-preference"]) {
        const cfg = { codec, width: W, height: H, bitrate, framerate: fps, hardwareAcceleration: hw, avc: { format: "avc" } };
        try { if ((await VideoEncoder.isConfigSupported(cfg)).supported) return cfg; } catch {}
      }
    }
    return null;
  }

  async function pickAudioConfig(sampleRate) {
    if (typeof AudioEncoder === "undefined") return null;
    for (const [codec, mux] of [["mp4a.40.2", "aac"], ["opus", "opus"]]) {
      const cfg = { codec, sampleRate, numberOfChannels: 2, bitrate: 160000 };
      if (mux === "aac") cfg.aac = { format: "aac" }; // raw frames, not ADTS
      try { if ((await AudioEncoder.isConfigSupported(cfg)).supported) return { cfg, mux }; } catch {}
    }
    return null;
  }

  // Fast path: encode faster than real time with WebCodecs into a real MP4.
  async function encodeWebCodecs(film, audio, vcfg, fps, onProgress) {
    const { W, H, total } = film;
    const acfg = audio ? await pickAudioConfig(audio.sampleRate) : null;
    const muxer = new Mp4Muxer.Muxer({
      target: new Mp4Muxer.ArrayBufferTarget(),
      video: { codec: "avc", width: W, height: H, frameRate: fps },
      audio: acfg ? { codec: acfg.mux, numberOfChannels: 2, sampleRate: audio.sampleRate } : undefined,
      fastStart: "in-memory",
      firstTimestampBehavior: "offset",
    });
    let failure = null;
    const venc = new VideoEncoder({ output: (c, m) => muxer.addVideoChunk(c, m), error: (e) => (failure = e) });
    venc.configure(vcfg);

    const canvas = new OffscreenCanvas(W, H);
    const ctx = canvas.getContext("2d", { alpha: false });
    ctx.imageSmoothingQuality = "high";
    const nframes = Math.round(total * fps);
    for (let f = 0; f < nframes; f++) {
      if (failure) throw failure;
      film.drawFrame(ctx, f / fps);
      const frame = new VideoFrame(canvas, { timestamp: Math.round((f * 1e6) / fps), duration: Math.round(1e6 / fps) });
      venc.encode(frame, { keyFrame: f % (fps * 2) === 0 });
      frame.close();
      while (venc.encodeQueueSize > 6) await new Promise((r) => setTimeout(r, 1));
      if (f % 5 === 0) { onProgress(f / nframes); await new Promise((r) => setTimeout(r, 0)); }
    }
    await venc.flush();
    venc.close();

    let audioChunks = 0;
    if (acfg) {
      const isAac = acfg.mux === "aac";
      let sentConfig = false;
      const aenc = new AudioEncoder({
        output: (chunk, meta) => {
          // Some browsers (Firefox) emit ADTS-framed AAC and/or omit the decoder config.
          // MP4 needs raw AAC frames plus an AudioSpecificConfig, so normalise both.
          if (isAac) {
            const data = new Uint8Array(chunk.byteLength);
            chunk.copyTo(data);
            if (data.length > 7 && data[0] === 0xff && (data[1] & 0xf0) === 0xf0) {
              const hdr = data[1] & 1 ? 7 : 9;
              chunk = new EncodedAudioChunk({ type: "key", timestamp: chunk.timestamp, duration: chunk.duration ?? undefined, data: data.subarray(hdr) });
            }
            if (!sentConfig) {
              const dc = meta?.decoderConfig || {};
              const desc = dc.description && dc.description.byteLength ? dc.description : audioSpecificConfig(audio.sampleRate, 2);
              meta = { decoderConfig: { codec: "mp4a.40.2", sampleRate: audio.sampleRate, numberOfChannels: 2, ...dc, description: desc } };
            }
          }
          sentConfig = true;
          audioChunks++;
          muxer.addAudioChunk(chunk, meta);
        },
        error: (e) => (failure = e),
      });
      aenc.configure(acfg.cfg);
      const sr = audio.sampleRate, L = audio.getChannelData(0), R = audio.getChannelData(1);
      const step = 4096;
      for (let i = 0; i < audio.length; i += step) {
        const len = Math.min(step, audio.length - i);
        const buf = new Float32Array(len * 2);
        buf.set(L.subarray(i, i + len), 0);
        buf.set(R.subarray(i, i + len), len);
        const ad = new AudioData({ format: "f32-planar", sampleRate: sr, numberOfFrames: len, numberOfChannels: 2, timestamp: Math.round((i * 1e6) / sr), data: buf });
        aenc.encode(ad);
        ad.close();
      }
      await aenc.flush();
      aenc.close();
      if (failure) throw failure;
    }
    muxer.finalize();
    return {
      blob: new Blob([muxer.target.buffer], { type: "video/mp4" }),
      ext: "mp4",
      audioDropped: !!audio && audioChunks === 0,
      codecs: `видео ${vcfg.codec}` + (audio ? `, звук ${acfg ? acfg.mux.toUpperCase() : "нет"} (${audioChunks} фр.)` : ""),
    };
  }

  // AAC-LC AudioSpecificConfig (ISO 14496-3): objectType 2, sampling index, channels.
  function audioSpecificConfig(sampleRate, channels) {
    const rates = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350];
    const idx = Math.max(0, rates.indexOf(sampleRate));
    const v = (2 << 11) | (idx << 7) | (channels << 3);
    return new Uint8Array([v >> 8, v & 0xff]);
  }

  // Fallback for browsers without WebCodecs: record the canvas in real time.
  async function encodeRecorder(film, audio, fps, onProgress) {
    const { W, H, total } = film;
    const canvas = document.createElement("canvas");
    canvas.width = W; canvas.height = H;
    const ctx = canvas.getContext("2d", { alpha: false });
    const stream = canvas.captureStream(fps);
    let actx = null, audioState = "";
    if (audio) {
      actx = new AudioContext({ sampleRate: audio.sampleRate });
      const dest = actx.createMediaStreamDestination();
      const src = actx.createBufferSource();
      src.buffer = audio; src.connect(dest);
      dest.stream.getAudioTracks().forEach((t) => stream.addTrack(t));
      await actx.resume().catch(() => {}); // autoplay policy may start it suspended
      audioState = actx.state;
      src.start();
    }
    const types = ["video/mp4;codecs=avc1", "video/mp4", "video/webm;codecs=vp9,opus", "video/webm"];
    const mimeType = types.find((t) => window.MediaRecorder && MediaRecorder.isTypeSupported(t));
    if (!mimeType) throw new Error("Браузер не умеет записывать видео. Откройте страницу в свежем Chrome, Edge или Safari.");
    const rec = new MediaRecorder(stream, { mimeType, videoBitsPerSecond: W > 800 ? 10e6 : 5e6 });
    const parts = [];
    rec.ondataavailable = (e) => e.data.size && parts.push(e.data);
    const done = new Promise((r) => (rec.onstop = r));
    rec.start(250);
    const t0 = performance.now();
    await new Promise((resolve) => {
      const tick = () => {
        const t = (performance.now() - t0) / 1000;
        film.drawFrame(ctx, Math.min(t, total));
        onProgress(Math.min(1, t / total));
        if (t >= total) return resolve();
        requestAnimationFrame(tick);
      };
      tick();
    });
    rec.stop();
    await done;
    actx?.close();
    const ext = mimeType.startsWith("video/mp4") ? "mp4" : "webm";
    const codecs = `запись в реальном времени, ${mimeType}` + (audio ? `, звук: ${audioState === "running" ? "да" : "заблокирован (" + audioState + ")"}` : "");
    return { blob: new Blob(parts, { type: mimeType.split(";")[0] }), ext, audioDropped: !!audio && audioState !== "running", codecs };
  }

  async function render(opts, onProgress = () => {}) {
    const fps = 30;
    const film = await build(opts);
    try {
      const audio = await prepareAudio(opts.music, film.total, opts.musicVolume).catch(() => {
        throw new Error("Не удалось прочитать музыкальный файл. Попробуйте MP3.");
      });
      const bitrate = (QUALITY[opts.quality] || QUALITY.fullhd)[2];
      const vcfg = typeof OffscreenCanvas !== "undefined" ? await pickVideoConfig(film.W, film.H, bitrate, fps) : null;
      return vcfg ? await encodeWebCodecs(film, audio, vcfg, fps, onProgress) : await encodeRecorder(film, audio, fps, onProgress);
    } finally {
      film.close();
    }
  }

  async function preview(canvas, opts, t) {
    const film = await build(opts);
    canvas.width = film.W; canvas.height = film.H;
    film.drawFrame(canvas.getContext("2d"), t);
    film.close();
  }

  return { render, preview, QUALITY };
})();
