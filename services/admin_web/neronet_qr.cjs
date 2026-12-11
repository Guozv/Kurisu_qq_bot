// Runs in the target container. Never write screenshots, codes, or account data to disk.
"use strict";
const {execFileSync} = require("node:child_process");
const action = process.argv[2];
const pages = {"320x460": [160, 281], "640x424": [506, 215]};
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const run = (file, args, input) => execFileSync(file, args, {
  input, stdio: ["pipe", "pipe", "ignore"], timeout: 1400, maxBuffer: 1024 * 1024,
});
async function waiting() {
  try {
    const r = await fetch("http://127.0.0.1:5100/status?format=json",
      {signal: AbortSignal.timeout(1000), redirect: "error"});
    if (r.status !== 503) return null;
    const s = await r.json();
    if (s.state !== "login-wait" || s.ready !== false || s.attached !== false ||
        s.waitingForLogin !== true || s.guarded !== false ||
        !Number.isInteger(s.pid) || s.pid <= 1 || !Number.isFinite(Date.parse(s.waitingSince))) return null;
    process.kill(s.pid, 0);
    return JSON.stringify([s.instance, s.pid, s.waitingSince]);
  } catch { return null; }
}
function loginWindow() {
  try {
    const ids = run("xdotool", ["search", "--onlyvisible", "--class", "^qq$"])
      .toString().trim().split(/\s+/).filter(s => /^\d+$/.test(s));
    const candidates = [];
    for (const id of ids.slice(0, 12)) {
      const g = run("xdotool", ["getwindowgeometry", "--shell", id]).toString();
      const size = [g.match(/^WIDTH=(\d+)$/m)?.[1], g.match(/^HEIGHT=(\d+)$/m)?.[1]].join("x");
      if (pages[size]) candidates.push({id, size, point: pages[size]});
    }
    return candidates.length === 1 ? candidates[0] : null;
  } catch { return null; }
}
function decode(shot) {
  try {
    const code = run("zbarimg", ["-q", "--raw", "-"], shot).toString().trim();
    if (code.length > 512 || !/^[\x21-\x7e]+$/.test(code)) return null;
    const u = new URL(code);
    return u.protocol === "https:" && /\.qq\.com$/.test(u.hostname) &&
      !u.username && !u.password && !u.port && u.search ? code : null;
  } catch { return null; }
}
function snapshot(w) {
  const shot = run("import", ["-window", w.id, "png:-"]);
  return {shot, code: decode(shot)};
}
async function main() {
  const state = await waiting();
  if (!state) return 10;
  if (action === "state") { process.stdout.write("waiting"); return 0; }
  if (!["read", "refresh"].includes(action)) return 12;
  const w = loginWindow();
  if (!w) return 11;
  let {shot, code} = snapshot(w);
  if (!code && action === "refresh" && expired(w, shot)) {
    if (await waiting() !== state || loginWindow()?.id !== w.id) return 10;
    // Refuse to click if the window changed while preparing the refresh.
    const before = snapshot(w);
    if (before.code || !expired(w, before.shot) || await waiting() !== state) return 10;
    run("xdotool", ["mousemove", "--window", w.id, ...w.point.map(String), "click", "1"]);
    for (let i = 0; i < 5 && !code; i++) {
      await sleep(450);
      if (await waiting() !== state || loginWindow()?.id !== w.id) return 10;
      ({code} = snapshot(w));
    }
  }
  if (!code) return 11;
  const png = run("qrencode", ["-s", "8", "-m", "4", "-o", "-"], Buffer.from(code));
  if (await waiting() !== state || loginWindow()?.id !== w.id) return 10;
  process.stdout.write(png);
  return 0;
}
function expired(w, shot) {
  // QQ 3.2.36's verified 320x460 expired screen: warning-red text above
  // the centered refresh glyph. Unknown layouts must never receive clicks.
  if (w.size !== "320x460") return false;
  const pixels = run("convert", ["png:-", "-crop", "120x65+100+228", "+repage",
    "-colorspace", "sRGB", "-depth", "8", "rgb:-"], shot);
  if (pixels.length !== 120 * 65 * 3) return false;
  let warning = 0, glyph = 0;
  for (let y = 0; y < 65; y++) for (let x = 0; x < 120; x++) {
    const i = (y * 120 + x) * 3;
    const [r, g, b] = pixels.subarray(i, i + 3);
    if (y >= 5 && y <= 21 && r > 230 && g >= 60 && g <= 115 && b >= 35 && b <= 85) warning++;
    if (y >= 42 && x >= 45 && x <= 75 && r < 100 && r === g && g === b) glyph++;
  }
  return warning >= 150 && glyph >= 20;
}
main().then(code => { process.exitCode = code; }, () => { process.exitCode = 12; });
