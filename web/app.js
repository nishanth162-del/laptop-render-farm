"use strict";
const $ = id => document.getElementById(id);
let state = null, timer = null, uploading = false;

// ------------------------------------------------------------------ helpers

function make(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name in node) node[name] = value;
    else node.setAttribute(name, value);
  }
  node.append(...children.filter(c => c !== null && c !== undefined && c !== false));
  return node;
}

function time(seconds) {
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

// "about 2 h 5 min left, done around Tue 03:40"
function eta(seconds) {
  const at = new Date(Date.now() + seconds * 1000);
  const day = at.toDateString() === new Date().toDateString() ? {} : { weekday: "short" };
  return `about ${time(seconds)} left, done around ${at.toLocaleString([], { ...day, hour: "numeric", minute: "2-digit" })}`;
}

const list = (numbers, most = 12) => numbers.slice(0, most).join(", ") + (numbers.length > most ? "…" : "");
const gigabytes = megabytes => `${(megabytes / 1024).toFixed(megabytes < 10240 ? 1 : 0)} GB`;

const frames = n => `${n} ${n === 1 ? "frame" : "frames"}`;

async function ask(path, data) {
  const answer = await fetch("/api/" + path, data === undefined ? {} :
    { method: "POST", headers: { "X-Farm": "1", "Content-Type": "application/json" }, body: JSON.stringify(data) });
  const result = await answer.json();
  if (answer.status === 401) { showLogin(); throw new Error("signed out"); }
  if (!answer.ok) throw new Error(result.error);
  return result;
}

async function act(path, data = {}) {
  try { await ask(path, data); } catch (problem) { if (problem.message !== "signed out") alert(problem.message); }
  refresh();
}

// ------------------------------------------------------------------- sign in

function showLogin() {
  clearTimeout(timer);
  $("farm").hidden = true;
  $("login").hidden = false;
  $("password").focus();
}

$("login-form").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await ask("login", { password: $("password").value });
    $("login-error").textContent = $("password").value = "";
    refresh();
  } catch (problem) { $("login-error").textContent = problem.message; }
});

// ------------------------------------------------------------------- renders

const STATES = {
  checking: "Checking the project", held: "Needs a look", previewed: "Preview ready", queued: "In line", paused: "Paused",
  joining: "Joining the frames into a video", done: "Finished", failed: "Some frames failed", broken: "Cannot render",
};

// Sends a file in pieces. When the connection drops, it waits and goes on where it was.
async function sendFile(file, note) {
  const name = [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, "0")).join("");
  const size = 4 * 1024 * 1024;
  let have = 0, tries = 0;
  if (!file.size) throw new Error("The file is empty.");
  while (have < file.size) {
    note(`Copying ${file.name}: ${Math.floor(100 * have / file.size)}%`);
    const result = await persist(() => post(`piece/${name}?at=${have}`, file.slice(have, have + size)), note);
    if (result.have === have && ++tries > 20) throw new Error("The copy did not go on. Please try again.");
    have = result.have;
  }
  return name;
}

async function post(path, body) {
  const answer = await fetch("/api/" + path, { method: "POST", headers: { "X-Farm": "1" }, body });
  const result = await answer.json();
  if (!answer.ok && answer.status !== 409) throw Object.assign(new Error(result.error), { said: true });
  return answer.ok ? result : Promise.reject(new Error(result.error));
}

// Tries again after a dropped connection, but not after a clear no from the manager.
async function persist(step, note) {
  for (let wait = 1; ; wait = Math.min(30, wait * 2)) {
    try { return await step(); } catch (problem) {
      if (problem.said) throw problem;
      note("The connection dropped. Trying again.");
      await new Promise(done => setTimeout(done, wait * 1000));
    }
  }
}

async function sendSound(job, file, note = () => {}) {
  const name = await sendFile(file, note);
  await post(`jobs/${job}/sound?name=${encodeURIComponent(file.name)}&upload=${name}`);
}

function soundButton(job) {
  const pick = make("input", { type: "file", accept: $("sound").accept, hidden: true, onchange: async () => {
    if (!pick.files[0]) return;
    try { await sendSound(job.id, pick.files[0]); } catch (problem) { alert(problem.message); }
    refresh();
  } });
  return make("span", {}, pick, make("button", { type: "button", onclick: () => pick.click() }, job.sound ? "Change sound" : "Add sound"));
}

function jobView(job) {
  const base = `jobs/${job.id}/`, preview = job.stage === "preview";
  const button = (text, action, kind = "", data = {}) =>
    make("button", { type: "button", className: kind, onclick: () => act(base + action, data) }, text);
  let status = STATES[job.state];
  if (job.state === "queued" && job.helpers)
    status = `${preview ? "Quick preview" : "Rendering"} on ${job.helpers} ${job.helpers === 1 ? "laptop" : "laptops"}`;
  const facts = [job.urgent && !job.video ? "Urgent" : "", status].filter(Boolean);
  if (job.total) facts.push(`${job.done} of ${frames(job.total)}`);
  if (job.left) facts.push(eta(job.left));
  if (job.full) facts.push(`the full render takes roughly ${time(job.full)}`);
  const shares = Object.entries(job.shares).sort((a, b) => b[1] - a[1]).map(([n, c]) => `${n} ${c}`).join(", ");
  const small = text => make("p", { className: "quiet" }, make("small", {}, text));

  const buttons = make("div", { className: "row" });
  if (job.state === "held") buttons.append(button("Render anyway", "start"));
  if (job.state === "previewed") buttons.append(button("Looks right, render it all", "approve", "main"));
  if (job.state === "paused") buttons.append(button("Continue", "resume", "main"));
  if (job.state === "queued") buttons.append(button("Pause", "pause"));
  if (job.state === "failed" || (job.state === "queued" && (job.problem || /failed|too big/.test(job.stuck)))) buttons.append(button("Try again", "retry", "main"));
  if (["queued", "paused", "held", "previewed"].includes(job.state)) buttons.append(button(job.urgent ? "Not urgent" : "Make urgent", "urgent", "", { urgent: !job.urgent }));
  if (job.video) buttons.append(make("a", { className: "button main", href: `/api/${base}video?download` }, "Download video"));
  if (!job.video && !preview && job.done && (job.state === "failed" || job.state === "done")) buttons.append(button("Make the video", "video"));
  if (!["checking", "broken"].includes(job.state)) buttons.append(soundButton(job));
  if (job.sound) buttons.append(button("Remove sound", "silent"));
  if (job.done) buttons.append(make("a", { className: "button", href: `/api/${base}frames.zip` }, "Download frames"));
  buttons.append(make("button", { type: "button", onclick: () => {
    if (confirm(`Delete "${job.name}" with its frames and video?`)) act(base + "delete");
  } }, "Delete"));

  const failed = Object.keys(job.failed), fixed = Object.entries(job.fixed), skipped = Object.entries(job.skipped);
  const picture = n => make("img", { src: `/api/${base}frame/${n}?round=${job.round}`, alt: `Frame ${n}` });
  return make("article", { className: "panel job" },
    make("div", { className: "top" },
      make("div", {},
        make("h3", {}, job.name),
        make("p", { className: "quiet" }, facts.join(" · ")),
        job.stuck && make("p", {}, job.stuck),
        shares && small(`Frames by laptop: ${shares}`),
        job.need > 500 && small(`Memory for this scene: ${gigabytes(job.need)}`),
        skipped.length && !job.stuck ? small("Not used: " + skipped.map(([n, why]) => `${n} (${why})`).join(", ")) : null,
        (job.sound || job.info.has_sound) && !preview
          ? small("Sound: " + [job.info.has_sound && "from the project", job.sound].filter(Boolean).join(" and ")) : null),
      job.latest !== null && !job.video && !preview ? picture(job.latest) : null),
    job.previews.length ? make("div", { className: "previews" }, ...job.previews.map(n =>
      make("figure", {}, picture(n), make("figcaption", {}, `Frame ${n}`)))) : null,
    job.total && !job.video ? make("progress", { max: job.total, value: job.done, "aria-label": "Frames finished" }) : null,
    ...job.warnings.filter(() => job.state === "held").map(w => make("p", { className: "notice" }, w)),
    job.error && make("p", { className: "bad" }, job.error),
    job.sound_note && make("p", { className: "notice" }, job.sound_note),
    failed.length ? make("p", { className: "bad" }, `Failed frames: ${list(failed, 20)}`) : null,
    fixed.length ? small("Rendered again because they looked wrong: " + list(fixed.map(([n, why]) => `${n} (${why})`), 6)) : null,
    job.checking.length ? small(`Being checked a second time: ${list(job.checking)}`) : null,
    job.black.length ? small(`Black on a second try too, so kept: frame ${list(job.black)}`) : null,
    job.problem && make("p", { className: "notice" }, `Last problem: ${job.problem}`),
    job.video && make("video", { src: `/api/${base}video`, controls: true, preload: "metadata" }),
    buttons);
}

// ------------------------------------------------------------------- laptops

function laptopView(laptop) {
  const save = change => act(`laptops/${laptop.id}/settings`, change);
  let status = laptop.why;
  if (laptop.task) {
    const t = laptop.task;
    status = `${t.job}, frame ${t.frame}: ${t.phase.toLowerCase()}, ${time(t.seconds)}`;
  } else if (laptop.note) status = laptop.note;
  else if (laptop.usable) status = "Free, waiting for work";
  const card = laptop.card.names.join(", ");
  const about = [card ? card + (laptop.card_memory ? `, ${gigabytes(laptop.card_memory)}` : "") : "No supported graphics card, uses the processor",
    laptop.memory ? `${gigabytes(laptop.memory)} memory` : "",
    laptop.speed ? (laptop.speed < 1.05 ? "Speed 1 (the slowest)" : `Speed ${laptop.speed.toFixed(1)} times the slowest`) : "",
    laptop.unreal && laptop.unreal.length ? `Unreal ${laptop.unreal.join(", ")}` : "",
    `Blender ${laptop.blenders.join(", ")}`, laptop.system].filter(Boolean);
  if (laptop.far) about.push("on another internet connection");
  if (laptop.sending) status += `. ${frames(laptop.sending)} on the way here`;
  const heat = [["Graphics card", laptop.heat.card], ["Processor", laptop.heat.processor]].filter(x => x[1]);
  if (heat.length) about.push(heat.map(([n, t]) => `${n} ${t} °C`).join(", "));
  if (laptop.frames) about.push(`${frames(laptop.frames)}, ${time(laptop.seconds / laptop.frames)} each`);
  const s = laptop.settings;
  const mode = make("select", { onchange: e => save({ mode: e.target.value }) },
    ...[["idle", "When not in use"], ["always", "Always"], ["paused", "Never"]].map(([value, text]) =>
      make("option", { value, selected: s.mode === value }, text)));
  const tick = (name, text) => make("label", { className: "tick" },
    make("input", { type: "checkbox", checked: s[name], onchange: e => save({ [name]: e.target.checked }) }), text);
  return make("article", { className: "panel laptop" + (laptop.online ? "" : " away") },
    make("div", {}, make("h3", {}, laptop.name), make("p", {}, status),
      make("p", { className: "quiet" }, make("small", {}, about.join(" · ")))),
    make("div", { className: "controls" },
      make("label", {}, "Render", mode),
      s.mode === "idle" && make("label", {}, "After (minutes)",
        make("input", { type: "number", min: 1, max: 240, value: s.idle_minutes, onchange: e => save({ idle_minutes: Number(e.target.value) }) })),
      make("label", {}, "Pause above (°C)",
        make("input", { type: "number", min: 50, max: 105, value: s.hot, title: "For the graphics card. The processor may get 10 degrees hotter.",
          onchange: e => save({ hot: Number(e.target.value) }) })),
      tick("battery", "On battery too"), tick("cpu_only", "Processor only"),
      !laptop.online && make("button", { type: "button", onclick: () => act(`laptops/${laptop.id}/remove`) }, "Remove")));
}

// ---------------------------------------------------------------- refreshing

// Rebuild a card only when it changed, and never while someone is using it.
function fill(box, items, view, empty) {
  if (!items.length) {
    if (box.dataset.empty !== "1") { box.replaceChildren(make("p", { className: "quiet" }, empty)); box.dataset.empty = "1"; }
    return;
  }
  if (box.dataset.empty === "1") { box.replaceChildren(); box.dataset.empty = ""; }
  const old = new Map([...box.children].map(c => [c.dataset.id, c]));
  items.forEach((item, place) => {
    const text = JSON.stringify(item), id = String(item.id);
    let card = old.get(id);
    old.delete(id);
    const inUse = card && card.contains(document.activeElement) && /^(SELECT|INPUT|VIDEO)$/.test(document.activeElement.tagName);
    const playing = card && [...card.querySelectorAll("video")].some(v => !v.paused);
    if (!card || (card.made !== text && !inUse && !playing)) {
      const fresh = view(item);
      fresh.dataset.id = id;
      fresh.made = text;
      if (card) card.replaceWith(fresh);
      card = fresh;
    }
    if (box.children[place] !== card) box.insertBefore(card, box.children[place] || null);
  });
  old.forEach(card => card.remove());
}

async function refresh() {
  clearTimeout(timer);
  try {
    state = await ask("state");
    $("offline").hidden = true;
  } catch (problem) {
    if (problem.message === "signed out") return;
    $("offline").hidden = false;
    timer = setTimeout(refresh, 3000);
    return;
  }
  $("login").hidden = true;
  $("farm").hidden = false;
  const online = state.laptops.filter(l => l.online), busy = online.filter(l => l.task);
  $("summary").textContent = `${online.length} of ${state.laptops.length} laptops connected, ${busy.length} rendering. `
    + `${Math.floor(state.free_disk / 1e9)} GB free on this disk.`;
  $("scripts-field").hidden = !state.local;
  $("unreal-field").hidden = !state.unreal.length;
  $("alerts-on").checked = state.alerts.on;
  $("alerts-more").hidden = !state.alerts.on;
  $("alerts-topic").textContent = state.alerts.topic;
  $("alerts-finished").checked = state.alerts.finished;
  $("alerts-problem").checked = state.alerts.problem;
  if (state.alerts.error) $("alerts-note").textContent = `The last alert was not sent: ${state.alerts.error}`;
  $("blender-field").hidden = state.blenders.length < 2;
  const pick = document.querySelector("[name=blender]");
  if (pick.options.length !== state.blenders.length)
    pick.replaceChildren(...state.blenders.map(v => make("option", { value: v, selected: v === state.newest }, v)));
  fill($("jobs"), state.jobs, jobView, "Nothing yet. Add a project above.");
  fill($("laptops"), state.laptops, laptopView, "No laptops yet. Press Add a laptop. This computer can be one too.");
  timer = setTimeout(refresh, 2000);
}

// ---------------------------------------------------------------- new render

$("file").addEventListener("change", () => {
  const file = $("file").files[0];
  $("file-name").textContent = file ? file.name : "Choose a .blend file, or drop it here";
});
for (const name of ["dragover", "dragleave", "drop"])
  $("drop").addEventListener(name, () => $("drop").classList.toggle("over", name === "dragover"));

$("new-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.target, file = $("file").files[0];
  if (!file || uploading) return;
  const query = new URLSearchParams({ name: file.name }), sound = $("sound").files[0];
  const unreal = form.elements.unreal.checked;
  if (unreal) query.set("kind", "unreal");
  if (form.elements.urgent.checked) query.set("urgent", "1");
  if (event.submitter && event.submitter.name === "preview" && !unreal) query.set("preview", "1");
  const names = ["start", "end", "percent", "samples", "blender"].concat(unreal ? ["map", "sequence", "width", "height", "fps"] : []);
  for (const name of names) if (form.elements[name].value) query.set(name, form.elements[name].value);
  if (form.elements.scripts.checked) query.set("scripts", "1");
  const note = text => { $("upload-note").textContent = text; };
  const buttons = off => form.querySelectorAll("button").forEach(b => { b.disabled = off; });
  uploading = true;
  buttons(true);
  (async () => {
    const name = await sendFile(file, note);
    query.set("upload", name);
    query.set("once", name);        // asking twice must not add it twice
    const job = await persist(() => post("jobs?" + query), note);
    if (sound) await sendSound(job.id, sound, note);
    form.reset();
    $("file").dispatchEvent(new Event("change"));
    note("Added. It is being checked now.");
    refresh();
  })().catch(problem => note(problem.message || "That did not work.")).finally(() => { uploading = false; buttons(false); });
});

// ------------------------------------------------------------- add a laptop

async function showJoin() {
  const join = await ask("join"), far = $("join-far").checked;
  const ready = join.apps.find(a => a.address);
  $("join-setup").hidden = !far;
  $("join-ready").textContent = ready ? `This computer is connected with ${ready.app}. Do the same on the other laptop.`
    : join.apps.length ? `${join.apps[0].app} is installed on this computer, but not connected. Open it and sign in.`
      : "This computer has neither of them yet.";
  $("join-ready").className = ready ? "" : "notice";
  const address = far ? (ready ? `${ready.address}:${join.port}` : "") : join.address;
  $("join-blender").textContent = state.blenders.join(" or ");
  $("join-url").textContent = address ? "http://" + address : "the address that appears here once this computer is connected";
  $("join-address").textContent = address || join.address;
  $("join-password").textContent = join.password;
  $("join-key").textContent = join.key;
}
$("join-form").addEventListener("change", showJoin);
$("add-laptop").addEventListener("click", async () => { await showJoin(); $("join").showModal(); });
setInterval(() => { if ($("join").open) showJoin().catch(() => {}); }, 5000);

// ------------------------------------------------------------- phone alerts

for (const name of ["on", "finished", "problem"])
  $("alerts-" + name).addEventListener("change", e => act("alerts/settings", { [name]: e.target.checked }));
$("alerts-test").addEventListener("click", () => {
  $("alerts-note").textContent = "Sent. It should arrive within a few seconds.";
  act("alerts/test");
});

refresh();
