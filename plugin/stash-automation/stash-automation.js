// Shows the Stash Automation sidecar's status in the top bar, manages its queue and leftover files on a page, and subtitles in File Info.
(function () {
  "use strict";

  const PluginApi = window.PluginApi;
  if (!PluginApi) {
    console.error("[stash-automation] PluginApi is not available");
    return;
  }

  const React = PluginApi.React;
  const h = React.createElement;
  const { Button, ButtonGroup, OverlayTrigger, Popover, Spinner } = PluginApi.libraries.Bootstrap;
  const { Link, useHistory, useLocation } = PluginApi.libraries.ReactRouterDOM;

  const PLUGIN_ID = "stash-automation";
  const PAGE_PATH = "/stash-automation";
  const PAGE_SIZE = 50;
  const FILES_PER_REQUEST = 20;
  const REFRESH_MS = 15000;
  const REQUEST_REFRESH_MS = 5000;
  const REFRESH_HOUR_MS = 3600000;

  const STATES = {
    pending: "Waiting",
    running: "Working on it",
    failed: "Failed",
    skipped: "Skipped",
    finished: "Finished",
    not_scheduled: "Not scheduled",
  };
  const FILTERS = ["pending", "failed", "skipped", "finished", "not_scheduled"];
  const SKIP_REASONS = {
    little_speech: "too little speech",
    no_speech: "no speech found",
    no_audio: "no audio",
    no_usable_subtitle_cues: "no usable text",
    caption_removed: "subtitle removed",
    existing_external_caption: "already has a subtitle file",
    existing_embedded_caption: "already has a built-in subtitle",
    caption_already_exists: "a subtitle file appeared first",
    ambiguous_embedded_caption: "unclear which built-in subtitle to use",
    ambiguous_video_basename: "another video here has the same name",
    preferred_language_unavailable: "preferred language not available",
  };
  const REQUESTS = {
    remove: { waiting: "Will be removed", failed: "Could not remove the subtitle" },
    regenerate: { waiting: "Will be made again", failed: "Could not make a new subtitle" },
    restore: { waiting: "Will be restored", failed: "Could not restore the subtitle" },
    cancel: { failed: "Could not cancel" },
  };
  const WAITS_FOR = {
    video: "after the current video",
    pause: "when subtitle work is resumed",
    media: "when the video can be found",
    worker: "in a moment",
  };
  const REFUSALS = {
    being_processed: "the video is being processed",
    caption_edited_or_missing: "the subtitle file was edited or is missing",
    no_generated_caption: "Stash Automation has no subtitle for this video",
    not_finished: "the video is not finished yet",
    not_listed: "the video is not monitored",
    backfill_disabled: "older videos are not processed while backfill is off",
    no_saved_caption: "there is no saved copy",
    video_changed: "the video has changed since the copy was saved",
    other_caption_present: "another subtitle is in the way",
    media_unavailable: "the video or its storage is not available",
    nothing_to_cancel: "it has already started or was cancelled",
    subtitle_changed: "the subtitle was replaced after the request",
    changes_off: "Stash Automation is not making changes now",
    nothing_to_retry: "it is no longer failed or skipped",
    request_waiting: "a change to its subtitle is waiting",
    not_listed: "it is no longer in this list",
    folder_changed: "its files changed, so check them again",
    changed_recently: "something in it changed recently",
    location_not_allowed: "deleting is not allowed in this location",
    too_many_files: "it has too many files",
    storage_unavailable: "the media storage is not available",
    folders_off: "folder reports are turned off",
    failed: "an error occurred. See the sidecar's log",
  };
  const FOLDER_VIEWS = { review: "To review", kept: "Kept" };
  const FOLDER_ACTIONS = { keep: "keep", show: "show", delete: "delete the files in" };
  const KEEPS_FILES = {
    location_not_allowed: "Deleting is not allowed in this location.",
    too_many_files: "It has too many files to delete here.",
    unreadable: "Stash Automation cannot read this folder.",
    changes_off: "Dry run, nothing can be changed.",
  };
  const ERRORS = {
    unreachable: "Cannot reach Stash Automation. Check that it is running and that the address in the plugin settings is correct.",
    rejected: "Stash Automation did not accept the Stash API key. Check the key file used by the sidecar.",
    no_api_key: "Create an API key in Stash under Settings > Security, and give it to the sidecar.",
    mismatch: "The plugin and the sidecar do not match. Update both to the same release.",
  };

  // Requests

  async function graphql(query, variables) {
    const base = document.querySelector("base")?.getAttribute("href") || "/";
    const response = await fetch(`${base}graphql`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query, variables }),
    });
    const body = await response.json();
    if (body.errors?.length) throw new Error(body.errors[0].message);
    return body.data;
  }

  // Always resolves to { ok, data } or { ok, error, detail }.
  async function ask(args) {
    try {
      const data = await graphql(
        "mutation ($id: ID!, $args: Map!) { runPluginOperation(plugin_id: $id, args: $args) }",
        { id: PLUGIN_ID, args }
      );
      return data.runPluginOperation || { ok: false, error: "stash_error", detail: "The plugin returned nothing." };
    } catch (error) {
      return { ok: false, error: "stash_error", detail: error.message };
    }
  }

  const FILE_SCENES = "query ($ids: [ID!]) { findFiles(ids: $ids) { files { id ... on VideoFile { scenes { id } } } } }";

  // Map file IDs to scene IDs. Stash rejects the whole lookup if one file is gone, so then ask for each file.
  async function findScenes(ids) {
    const lookup = async (group) => (await graphql(FILE_SCENES, { ids: group })).findFiles.files;
    let files;
    try {
      files = ids.length ? await lookup(ids) : [];
    } catch {
      files = (await Promise.all(ids.map((id) => lookup([id]).catch(() => [])))).flat();
    }
    return Object.fromEntries(files.map((file) => [file.id, file.scenes?.[0]?.id]));
  }

  // One status shared by every part of the plugin. Stash draws the top bar buttons twice.
  const status = { result: null, pending: null, listeners: new Set(), viewers: 0, changes: 0 };

  function publishStatus(result) {
    status.result = result;
    status.listeners.forEach((listener) => listener(result));
  }

  function refreshStatus() {
    const { changes } = status;
    status.pending ??= ask({ operation: "status" }).then((result) => {
      status.pending = null;
      // An answer that a change overtook could show the state before it.
      if (changes !== status.changes) return refreshStatus();
      publishStatus(result);
    });
    return status.pending;
  }

  // Change the queue. Resolves to the answer.
  async function changeQueue(args) {
    status.changes += 1;
    const result = await ask(args);
    status.changes += 1;
    if (result.ok && result.data.subtitles) publishStatus(result);
    else await refreshStatus();
    return result;
  }

  setInterval(() => {
    if (status.viewers && !document.hidden) refreshStatus();
  }, REFRESH_MS);

  function useStatus() {
    const [result, setResult] = React.useState(status.result);
    React.useEffect(() => {
      status.listeners.add(setResult);
      if (status.result) setResult(status.result);
      else refreshStatus();
      return () => status.listeners.delete(setResult);
    }, []);
    return result;
  }

  // Refresh now, and regularly while this component is on the page.
  function useLiveStatus() {
    React.useEffect(() => {
      status.viewers += 1;
      refreshStatus();
      return () => {
        status.viewers -= 1;
      };
    }, []);
    return useStatus();
  }

  // Wording

  const fileName = (path) => path.split("/").pop();

  const count = (number, noun) => `${number} ${noun}${number === 1 ? "" : "s"}`;

  function fileSize(bytes) {
    if (bytes < 1000) return count(bytes, "byte");
    const units = ["bytes", "KB", "MB", "GB", "TB"];
    let unit = 0;
    let size = bytes;
    while (size >= 1000 && unit < units.length - 1) {
      size /= 1000;
      unit += 1;
    }
    return `${size.toFixed(size < 10 ? 1 : 0)} ${units[unit]}`;
  }

  function languageName(code) {
    if (!code) return "Unknown language";
    try {
      return new Intl.DisplayNames(["en"], { type: "language" }).of(code) || code;
    } catch {
      return code;
    }
  }

  function day(value) {
    return new Date(value).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function time(value) {
    return new Date(value).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  }

  function describeJob(job) {
    if (job.state === "skipped") return `Skipped: ${SKIP_REASONS[job.skip_reason] || job.skip_reason || "no reason recorded"}`;
    if (job.state === "pending" && job.retry_at && new Date(job.retry_at) > new Date()) {
      return `Waiting, tries again ${time(job.retry_at)}`;
    }
    return STATES[job.state] || job.state;
  }

  function describeCaption(caption) {
    const language = languageName(caption.language);
    const added = caption.written_at ? `, added ${day(caption.written_at)}` : "";
    if (caption.state === "changed_or_missing") return `${language}${added}, but edited or missing now`;
    if (caption.state === "unavailable") return `${language}${added}. The media storage is not available`;
    return `${language}${added}`;
  }

  function summarize(result) {
    if (!result) return { tone: "unknown", label: "Checking", attention: false };
    if (!result.ok) return { tone: "problem", label: "Not connected", attention: true };
    const { health, subtitles, enabled } = result.data;
    const failed = enabled && subtitles.counts.failed > 0;
    if (health) return { tone: "problem", label: "Problem", attention: true };
    if (enabled && subtitles.pause !== "none") {
      return { tone: "paused", label: subtitles.pause === "all" ? "Paused" : "Backfill paused", attention: failed };
    }
    return { tone: "running", label: "Running", attention: failed };
  }

  function subtitleActivity(data) {
    const { subtitles } = data;
    if (!data.enabled) return "Turned off";
    if (data.mode !== "apply") return "Dry run, nothing is processed";
    const paused = subtitles.pause === "all";
    if (subtitles.current) return `Working on ${fileName(subtitles.current.path)}${paused ? ", then paused" : ""}`;
    if (paused) return "Paused until you resume";
    if (subtitles.hold_until) return `Waiting for Subgen until ${time(subtitles.hold_until * 1000)}`;
    return "Idle";
  }

  function describeRequest({ action, reason, waits_for: waitsFor }) {
    const wording = REQUESTS[action] || { waiting: action, failed: action };
    return reason ? `${wording.failed}: ${REFUSALS[reason] || reason}` : `${wording.waiting} ${WAITS_FOR[waitsFor] || ""}`.trim();
  }

  const describeFailure = ({ error, detail }) =>
    (error === "refused" ? REFUSALS[detail] || detail : ERRORS[error] || detail || error);

  // What Stash's player shows, so that a reload is suggested only after a real change.
  const playable = (record) => JSON.stringify((record?.captions || []).map((caption) => [caption.language, caption.written_at]));

  // Shared pieces

  function Problem({ result }) {
    return h("div", { className: "stash-automation-problem", role: "alert" },
      h("p", null, ERRORS[result.error] || "Stash Automation could not answer."),
      result.detail && h("details", null, h("summary", null, "Details"), h("code", null, result.detail)));
  }

  function Loading() {
    return h("div", { className: "stash-automation-loading", role: "status" },
      h(Spinner, { animation: "border", size: "sm" }), " Loading…");
  }

  function StatusLabel({ result }) {
    const { tone, label } = summarize(result);
    return h("span", { className: `stash-automation-label stash-automation-${tone}` }, label);
  }

  function StatusFacts({ data, panel }) {
    const { counts } = data.subtitles;
    const fact = (name, value) => h("div", { key: name }, h("dt", null, name), h("dd", null, value));
    return h(React.Fragment, null,
      data.health && h("p", { className: "stash-automation-problem", role: "alert" }, data.health),
      h("dl", { className: "stash-automation-facts" },
        fact("Subtitles", subtitleActivity(data)),
        data.enabled && fact("Waiting", counts.pending),
        data.enabled && fact("Failed", counts.failed),
        panel && data.folders?.review > 0 && fact("Folders", `${data.folders.review} to review`)));
  }

  // Top bar icon and panel

  function PanelBody({ close }) {
    const result = useLiveStatus();
    React.useEffect(() => {
      const onKey = (event) => event.key === "Escape" && close();
      document.addEventListener("keydown", onKey);
      return () => document.removeEventListener("keydown", onKey);
    }, [close]);
    return h("div", { className: "stash-automation-panel" },
      h("div", { className: "stash-automation-panel-title" }, h("strong", null, "Stash Automation"), h(StatusLabel, { result })),
      !result ? h(Loading) : result.ok ? h(StatusFacts, { data: result.data, panel: true }) : h(Problem, { result }),
      h(Link, { to: PAGE_PATH, className: "btn btn-secondary btn-sm btn-block", onClick: close }, "Open queue"));
  }

  function Icon() {
    // A page of subtitles: a frame with two lines of text.
    return h("svg", { viewBox: "0 0 24 24", width: "1.25em", height: "1.25em", fill: "none", stroke: "currentColor",
      strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true },
    h("rect", { x: 2, y: 4, width: 20, height: 16, rx: 3 }),
    h("path", { d: "M6 12h5M14 12h4M6 16h8M17 16h1" }));
  }

  // Themes for Stash often leave popovers out, so give the panel the colors of the bar it hangs from.
  function matchTheme() {
    const bar = document.querySelector(".top-nav");
    if (!bar) return;
    const root = document.documentElement.style;
    const { backgroundColor, color } = getComputedStyle(bar);
    root.setProperty("--stash-automation-bar", backgroundColor);
    root.setProperty("--stash-automation-text", color);
    // Only an opaque page color keeps the panel readable. Without one, the stylesheet's default applies.
    const page = getComputedStyle(document.body).backgroundColor;
    root.setProperty("--stash-automation-backdrop", page.startsWith("rgb(") ? page : "");
  }

  function TopBarButton() {
    const result = useStatus();
    const [show, setShow] = React.useState(false);
    const [placement, setPlacement] = React.useState("bottom");
    const close = React.useCallback(() => setShow(false), []);
    // Stash moves the bar to the bottom of the screen on phones.
    const place = (event) => {
      matchTheme();
      setPlacement(event.currentTarget.getBoundingClientRect().top > window.innerHeight / 2 ? "top" : "bottom");
    };
    React.useEffect(matchTheme, []);
    const id = React.useMemo(() => `stash-automation-panel-${Math.random().toString(36).slice(2)}`, []);
    const { label, attention } = summarize(result);
    const failed = result?.ok && result.data.enabled ? result.data.subtitles.counts.failed : 0;
    const title = `Stash Automation: ${label}${failed ? `, ${failed} failed` : ""}`;
    const panel = h(Popover, { id, className: "stash-automation-popover" }, h(Popover.Content, null, h(PanelBody, { close })));
    return h(OverlayTrigger, { trigger: "click", placement, rootClose: true, show, onToggle: setShow, overlay: panel },
      h(Button, { className: "nav-utility minimal stash-automation-button", title, "aria-label": title, "aria-expanded": show, onClick: place },
        h(Icon), attention && h("span", { className: "stash-automation-dot" })));
  }

  // Parts of the page

  function Filters({ label, names, options, chosen, counts, choose }) {
    return h("div", { className: "stash-automation-filters", role: "group", "aria-label": label }, options.map((name) =>
      h(Button, { key: name, size: "sm", variant: name === chosen ? "primary" : "secondary", "aria-pressed": name === chosen,
        onClick: () => choose(name) }, names[name], counts[name] !== undefined && ` ${counts[name]}`)));
  }

  // Says what a button did. It takes the focus, because the button that was used disappears.
  function Outcome({ box, text, problem }) {
    return h("div", { ref: box, tabIndex: -1, role: "status",
      className: `stash-automation-outcome${problem ? " stash-automation-problem" : ""}` }, text);
  }

  function Pages({ page, total, show }) {
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    if (pages <= 1 && page <= 1) return null;
    return h("div", { className: "stash-automation-pages" },
      h(ButtonGroup, null,
        h(Button, { variant: "secondary", disabled: page <= 1, onClick: () => show(Math.min(page - 1, pages)) }, "Previous"),
        h(Button, { variant: "secondary", disabled: page >= pages, onClick: () => show(page + 1) }, "Next")),
      h("span", null, `Page ${page} of ${pages}`));
  }

  // Subtitle queue

  function JobRow({ job, sceneId, retry }) {
    const name = fileName(job.path);
    return h("li", null,
      h("div", { className: "stash-automation-job" },
        h("div", { className: "stash-automation-name", title: job.path }, sceneId ? h(Link, { to: `/scenes/${sceneId}` }, name) : name),
        h("div", { className: "stash-automation-result" },
          describeJob(job),
          job.caption_written_at && h("span", { className: "text-muted" }, ` · subtitle added ${day(job.caption_written_at)}`),
          job.last_error &&
            h("details", null, h("summary", null, "Details"), h("code", null, job.last_error)))),
      job.retry && h("div", { className: "stash-automation-actions" },
        h(Button, { size: "sm", variant: "secondary", "aria-label": `Retry: ${name}`, onClick: () => retry(job) }, "Retry")));
  }

  function PauseButton({ data }) {
    const [busy, setBusy] = React.useState(false);
    const [problem, setProblem] = React.useState(null);
    if (!data.manage) return null;
    const paused = data.subtitles.pause !== "none";
    async function change() {
      if (busy) return;
      setBusy(true);
      setProblem(null);
      const result = await changeQueue({ operation: "pause", paused: !paused });
      setBusy(false);
      if (!result.ok) setProblem(`Could not ${paused ? "resume" : "pause"}: ${describeFailure(result)}`);
    }
    // A disabled button would lose the keyboard focus.
    return h(React.Fragment, null,
      h("div", { className: "stash-automation-actions" },
        h(Button, { size: "sm", variant: paused ? "primary" : "secondary", "aria-disabled": busy, onClick: change }, paused ? "Resume" : "Pause")),
      problem && h("p", { className: "stash-automation-problem", role: "alert" }, problem));
  }

  function SubtitleQueue({ result }) {
    const history = useHistory();
    const query = new URLSearchParams(useLocation().search);
    const state = FILTERS.includes(query.get("state")) ? query.get("state") : "pending";
    const page = Math.max(1, parseInt(query.get("page"), 10) || 1);
    const [list, setList] = React.useState(null);
    const latest = React.useRef(0);
    const [retried, setRetried] = React.useState({ count: 0 });
    const outcome = React.useRef(null);
    const retrying = React.useRef(false);
    // Reload the list when the queue changes, not on every status check.
    const version = JSON.stringify([result.data.subtitles.counts, result.data.subtitles.current]);

    React.useEffect(() => {
      setList(null);
      setRetried(({ count }) => ({ count }));
    }, [state, page]);
    React.useEffect(() => {
      if (!result.data.enabled) return;
      const request = ++latest.current;
      const newest = () => request === latest.current;
      ask({ operation: "jobs", state, offset: (page - 1) * PAGE_SIZE }).then(async (answer) => {
        if (!newest()) return;
        setList({ answer, scenes: {} });
        if (!answer.ok) return;
        const scenes = await findScenes(answer.data.jobs.map((job) => job.file_id));
        if (newest()) setList({ answer, scenes });
      });
      return () => {
        latest.current += 1;
      };
    }, [state, page, version, retried.count]);

    // Without a job, retry every failed video.
    async function retry(job) {
      if (retrying.current) return;
      retrying.current = true;
      outcome.current?.focus({ preventScroll: true }); // The button that was used disappears.
      const answer = await changeQueue(job ? { operation: "retry", id: job.file_id } : { operation: "retry_failed" });
      retrying.current = false;
      const what = job ? fileName(job.path) : "the failed videos";
      const total = answer.data?.retried;
      setRetried(({ count }) => ({
        count: count + 1,
        problem: !answer.ok,
        text: !answer.ok ? `Could not retry ${what}: ${describeFailure(answer)}`
          : job ? `${what} is back in the queue.`
            : total === 1 ? "1 video is back in the queue." : `${total} videos are back in the queue.`,
      }));
    }

    const show = (nextState, nextPage) => history.push(`${PAGE_PATH}?state=${nextState}&page=${nextPage}`);
    const { counts } = result.data.subtitles;
    const total = list?.answer.ok ? list.answer.data.total : 0;
    const retryable = state === "failed" && list?.answer.ok ? list.answer.data.retryable : 0;

    let content;
    if (!list) content = h(Loading);
    else if (!list.answer.ok) content = h(Problem, { result: list.answer });
    else if (!list.answer.data.jobs.length) {
      content = h("p", { className: "text-muted" }, page > 1 ? "Nothing on this page." : "Nothing here.");
    } else {
      content = h("ul", { className: "stash-automation-jobs" }, list.answer.data.jobs.map((job) =>
        h(JobRow, { key: job.file_id, job, sceneId: list.scenes[job.file_id], retry })));
    }

    return h(React.Fragment, null,
      h(StatusFacts, { data: result.data }),
      result.data.enabled && h(React.Fragment, null,
        h("h3", null, "Subtitle queue"),
        h(Filters, { label: "Show", names: STATES, options: FILTERS, chosen: state, counts, choose: (name) => show(name, 1) }),
        h(Outcome, { box: outcome, ...retried }),
        retryable > 1 && h("div", { className: "stash-automation-actions" },
          h(Button, { size: "sm", variant: "secondary", onClick: () => retry() }, `Retry all ${retryable}`)),
        content,
        h(Pages, { page, total, show: (next) => show(state, next) })));
  }

  // Folders with leftover files

  function FolderRow({ folder, act }) {
    const [confirming, setConfirming] = React.useState(false);
    const question = React.useRef(null);
    const remove = React.useRef(null);
    const declined = React.useRef(false);
    // As in the scene section, the focus follows the question.
    React.useEffect(() => {
      if (confirming) question.current?.focus();
      else if (declined.current) remove.current?.focus();
      declined.current = false;
    }, [confirming]);
    const name = fileName(folder.path);
    const files = count(folder.file_count, "file");
    const more = folder.file_count - folder.files.length;
    const id = `stash-automation-folder-${folder.fingerprint}`;
    const early = folder.reason === "changed_recently";
    const deletable = folder.delete || early;
    const button = (label, onClick, extra) =>
      h(Button, { size: "sm", variant: "secondary", "aria-label": `${label}: ${name}`, onClick, ...extra }, label);
    const buttons = () => {
      if (folder.reason === "changes_off" || !folder.fingerprint) return null;
      if (folder.kept) return h("div", { className: "stash-automation-actions" }, button("Show again", () => act(folder, "show")));
      if (!confirming || !deletable) {
        return h("div", { className: "stash-automation-actions" }, button("Keep", () => act(folder, "keep")),
          deletable && button(early ? "Delete now" : `Delete ${files}`, () => setConfirming(true), { ref: remove }));
      }
      return h("div", { ref: question, tabIndex: -1, className: "stash-automation-confirm", role: "group", "aria-labelledby": id },
        h("p", { id }, early && "This folder changed recently, so check that nothing is still being downloaded to it. ",
          `Delete ${files} and the folder "${name}"? This cannot be undone.`),
        h("div", { className: "stash-automation-actions" },
          button("Delete", () => act(folder, "delete", early), { variant: "danger" }),
          button("Cancel", () => {
            declined.current = true;
            setConfirming(false);
          })));
    };
    return h("li", null,
      h("div", { className: "stash-automation-name" }, h("strong", null, name)),
      h("div", { className: "stash-automation-result text-muted" }, folder.path,
        folder.changed_at && ` · last change ${time(folder.changed_at * 1000)}`),
      folder.files.length > 0 && h("ul", { className: "stash-automation-files" }, folder.files.map((file) =>
        h("li", { key: file.name }, h("span", { className: "stash-automation-name" }, file.name),
          h("span", { className: "text-muted" }, fileSize(file.size)))),
      more > 0 && h("li", null, `and ${count(more, "more file")}`)),
      !folder.kept && folder.reason && h("div", { className: "stash-automation-result" },
        folder.reason === "changed_recently" ? `Can be deleted after ${time(folder.delete_after * 1000)}.`
          : KEEPS_FILES[folder.reason] || folder.reason),
      buttons());
  }

  function describeFolderChange(action, name, answer) {
    if (!answer.ok && action === "delete" && answer.error !== "refused") {
      return { problem: true, text: `No answer about deleting the files in ${name}. It may still be running, so check the list again in a minute.` };
    }
    if (!answer.ok) return { problem: true, text: `Could not ${FOLDER_ACTIONS[action]} ${name}: ${describeFailure(answer)}` };
    if (action === "keep") return { text: `${name} is kept as it is. It returns to the list if its files change.` };
    if (action === "show") return { text: `${name} is back in the list.` };
    const { removed, total, stopped, folder_removed: folderRemoved } = answer.data;
    if (stopped) {
      return { problem: true, text: `Deleted ${removed} of ${count(total, "file")} in ${name}. The rest were left alone, because ${
        stopped === "changed" ? "a file changed meanwhile." : "an error occurred. See the sidecar's log."}` };
    }
    return { text: `Deleted ${count(total, "file")}${folderRemoved ? ` and the folder ${name}.`
      : ` in ${name}. The folder itself could not be removed.`}` };
  }

  function FolderList({ result }) {
    const history = useHistory();
    const query = new URLSearchParams(useLocation().search);
    const view = query.get("list") === "kept" ? "kept" : "review";
    const page = Math.max(1, parseInt(query.get("page"), 10) || 1);
    const [answer, setAnswer] = React.useState(null);
    const latest = React.useRef(0);
    const [changed, setChanged] = React.useState({ count: 0 });
    const outcome = React.useRef(null);
    const busy = React.useRef(false);
    const counts = result.data.folders;
    const version = JSON.stringify(counts);

    React.useEffect(() => {
      setAnswer(null);
      setChanged((previous) => ({ count: previous.count }));
    }, [view, page]);
    React.useEffect(() => {
      const request = ++latest.current;
      let timer;
      ask({ operation: "folders", view, offset: (page - 1) * PAGE_SIZE }).then((next) => {
        if (request !== latest.current) return;
        setAnswer(next);
        // Offer the button as soon as a folder has been quiet for long enough.
        const ready = next.ok ? next.data.folders.map((folder) => folder.delete_after).filter(Boolean) : [];
        if (ready.length) {
          timer = setTimeout(() => setChanged((previous) => ({ ...previous, count: previous.count + 1 })),
            Math.min(REFRESH_HOUR_MS, Math.max(5000, Math.min(...ready) * 1000 - Date.now() + 1000)));
        }
      });
      return () => {
        latest.current += 1;
        clearTimeout(timer);
      };
    }, [view, page, version, changed.count]);

    async function act(folder, action, early) {
      if (busy.current) return;
      busy.current = true;
      outcome.current?.focus({ preventScroll: true });
      const { path, fingerprint } = folder;
      const done = await changeQueue({ operation: "folder", path, fingerprint, action, ...(early && { skip_wait: true }) });
      busy.current = false;
      setChanged((previous) => ({ count: previous.count + 1, ...describeFolderChange(action, fileName(path), done) }));
    }

    const show = (list, next) => history.push(`${PAGE_PATH}?view=folders&list=${list}&page=${next}`);
    let content;
    if (!answer) content = h(Loading);
    else if (!answer.ok) {
      content = answer.error === "refused"
        ? h("p", { className: "stash-automation-problem", role: "alert" }, `Cannot show the folders: ${describeFailure(answer)}`)
        : h(Problem, { result: answer });
    } else if (!answer.data.folders.length) {
      content = h("p", { className: "text-muted" }, page > 1 ? "Nothing on this page."
        : answer.data.total ? "These folders just changed. Check again in a few minutes." : "Nothing here.");
    } else {
      content = h("ul", { className: "stash-automation-jobs stash-automation-folders" }, answer.data.folders.map((folder) =>
        h(FolderRow, { key: `${folder.path}:${folder.fingerprint}`, folder: { ...folder, kept: view === "kept" }, act })));
    }
    return h(React.Fragment, null,
      result.data.health && h("p", { className: "stash-automation-problem", role: "alert" }, result.data.health),
      h("h3", null, "Folders with leftover files"),
      h("p", { className: "text-muted" }, "A video, audio file, or image was removed from these folders, and only other files remain."),
      h(Filters, { label: "Show", names: FOLDER_VIEWS, options: ["review", "kept"], chosen: view, counts, choose: (name) => show(name, 1) }),
      h(Outcome, { box: outcome, ...changed }),
      content,
      h(Pages, { page, total: answer?.ok ? answer.data.total : 0, show: (next) => show(view, next) }));
  }

  // Page

  function Page() {
    const result = useLiveStatus();
    const history = useHistory();
    const wanted = new URLSearchParams(useLocation().search).get("view") === "folders" ? "folders" : "subtitles";
    const folders = result?.ok ? result.data.folders : null;
    const view = folders ? wanted : "subtitles";
    return h("div", { className: "stash-automation-page" },
      h("div", { className: "stash-automation-heading" }, h("h2", null, "Stash Automation"), h(StatusLabel, { result }),
        result?.ok && h("span", { className: "text-muted" }, `Version ${result.data.version}`),
        result?.ok && result.data.enabled && h(PauseButton, { data: result.data })),
      folders && h(Filters, { label: "View", names: { subtitles: "Subtitles", folders: "Folders" }, options: ["subtitles", "folders"],
        chosen: view, counts: { folders: folders.review },
        choose: (name) => history.push(name === "folders" ? `${PAGE_PATH}?view=folders` : PAGE_PATH) }),
      !result ? h(Loading) : !result.ok ? h(Problem, { result }) : h(view === "folders" ? FolderList : SubtitleQueue, { result }));
  }

  // Scene section

  function FileActions({ record, name, busy, act }) {
    const [confirming, setConfirming] = React.useState(false);
    const question = React.useRef(null);
    const regenerate = React.useRef(null);
    const declined = React.useRef(false);
    // Each button that asks or answers disappears, so move the focus to what replaces it.
    React.useEffect(() => {
      if (confirming) question.current?.focus();
      else if (declined.current) regenerate.current?.focus();
      declined.current = false;
    }, [confirming]);
    const actions = record.actions || [];
    const possible = actions.includes("regenerate");
    React.useEffect(() => {
      if (!possible) setConfirming(false);
    }, [possible]);
    const waiting = record.request && !record.request.reason;
    const button = (label, onClick, more) =>
      h(Button, { key: label, size: "sm", variant: "secondary", disabled: busy, onClick, "aria-label": `${label}: ${name}`, ...more }, label);

    if (waiting) return h("div", { className: "stash-automation-actions" }, button("Cancel", () => act("cancel")));
    if (confirming && possible) {
      const id = `stash-automation-question-${record.file_id}`;
      return h("div", { ref: question, tabIndex: -1, className: "stash-automation-confirm", role: "group", "aria-labelledby": id },
        h("p", { id }, "Make a new subtitle? The video has none until it is ready. Newer videos in the queue go first, so an older ",
          "video can wait for a long time. The current subtitle is saved, so you can go back to it."),
        h("div", { className: "stash-automation-actions" },
          button("Make a new one", () => {
            setConfirming(false);
            act("regenerate");
          }, { variant: "primary" }),
          button("Keep this one", () => {
            declined.current = true;
            setConfirming(false);
          })));
    }
    if (!actions.length) return null;
    return h("div", { className: "stash-automation-actions" },
      actions.includes("remove") && button("Remove", () => act("remove")),
      possible && button("Regenerate", () => setConfirming(true), { ref: regenerate }),
      actions.includes("restore") && button(actions.includes("remove") ? "Use previous" : "Restore", () => act("restore")));
  }

  function FileState({ file, record, enabled, update }) {
    const [busy, setBusy] = React.useState(false);
    const [problem, setProblem] = React.useState(null);
    const [before, setBefore] = React.useState(null);
    const result = React.useRef(null);
    const used = React.useRef(null);
    // A refresh can remove the button that has the focus.
    React.useEffect(() => {
      if (!used.current || used.current.isConnected) return;
      used.current = null;
      if (document.activeElement === document.body) result.current?.focus({ preventScroll: true });
    });
    let lines;
    if (record?.captions?.length) lines = record.captions.map(describeCaption);
    else if (!enabled) lines = ["Subtitles are turned off in Stash Automation"];
    else if (!record || record.state === "not_monitored") lines = ["Not monitored by Stash Automation"];
    else if (record.state === "finished") lines = ["No subtitle from Stash Automation"];
    else lines = [describeJob(record)];

    async function act(action) {
      setBusy(true);
      setProblem(null);
      result.current?.focus(); // The button that was used disappears.
      const failure = await update(file.id, action);
      setBusy(false);
      if (!failure && action !== "cancel") setBefore((first) => first ?? playable(record));
      setProblem(failure && (failure.error === "refused"
        ? describeRequest({ action, reason: failure.detail }) : ERRORS[failure.error] || failure.detail || failure.error));
    }

    const settled = record && !record.request && ["finished", "skipped", "failed"].includes(record.state);
    const changed = before !== null && before !== playable(record);

    const noteFocus = (event) => {
      used.current = event.target;
    };

    return h("li", { onFocus: noteFocus },
      h("div", { className: "stash-automation-name", title: file.path }, fileName(file.path)),
      h("div", { ref: result, tabIndex: -1, className: "stash-automation-result", "aria-live": "polite" },
        lines.map((line, index) => h("div", { key: index }, line)),
        record?.request && h("div", { className: record.request.reason ? "stash-automation-problem" : "stash-automation-waiting" },
          describeRequest(record.request)),
        problem && h("div", { className: "stash-automation-problem", role: "alert" }, problem),
        changed && settled && h("div", null, "Reload the page in a minute or two to see this in the player."),
        enabled && !record?.captions?.length && record?.last_error &&
          h("details", null, h("summary", null, "Details"), h("code", null, record.last_error))),
      record && h(FileActions, { record, name: fileName(file.path), busy, act }));
  }

  async function askFiles(ids) {
    const records = {};
    let enabled = true;
    for (let start = 0; start < ids.length; start += FILES_PER_REQUEST) {
      const answer = await ask({ operation: "files", ids: ids.slice(start, start + FILES_PER_REQUEST) });
      if (!answer.ok) return answer;
      enabled = answer.data.enabled;
      answer.data.files.forEach((record) => {
        records[record.file_id] = record;
      });
    }
    return { ok: true, data: records, enabled };
  }

  function SceneSubtitles({ files }) {
    const section = React.useRef(null);
    const [open, setOpen] = React.useState(false);
    const [answer, setAnswer] = React.useState(null);

    // Stash builds this tab with the page and hides it. It gets a size when it is opened.
    React.useEffect(() => {
      const observer = new ResizeObserver((entries) => {
        setOpen(entries[entries.length - 1].contentRect.width > 0);
      });
      observer.observe(section.current);
      return () => observer.disconnect();
    }, []);

    // Refreshes never overlap. One that a button overtook is repeated, so that it cannot show an older state.
    const live = React.useRef({ open: false, refreshing: false, changes: 0 }).current;
    async function refresh() {
      if (live.refreshing) return;
      live.refreshing = true;
      let result, changes;
      do {
        changes = live.changes;
        result = await askFiles(files.map((file) => file.id));
      } while (live.open && changes !== live.changes);
      live.refreshing = false;
      if (!live.open) return;
      // Keep the last known state on the page during an outage.
      setAnswer((previous) => (result.ok
        ? { data: result.data, enabled: result.enabled, problem: null } : { ...previous, problem: result }));
    }

    React.useEffect(() => {
      live.open = open;
      if (open) refresh();
      return () => {
        live.open = false;
      };
    }, [open]);

    // Follow requests, running work, and outages while the tab is open.
    React.useEffect(() => {
      if (!open || !answer) return;
      const records = Object.values(answer.data || {});
      const waiting = records.some((record) => record.request && !record.request.reason);
      const working = records.some((record) => ["pending", "running"].includes(record.state));
      if (!answer.problem && !waiting && !working) return;
      const timer = setInterval(() => {
        if (!document.hidden) refresh();
      }, waiting && !answer.problem ? REQUEST_REFRESH_MS : REFRESH_MS);
      return () => clearInterval(timer);
    }, [open, answer]);

    // Resolves to the failed answer, or to nothing.
    async function update(id, action) {
      live.changes += 1;
      const result = await ask({ operation: "request", id, action });
      live.changes += 1;
      if (!result.ok) {
        if (live.open) refresh();
        return result;
      }
      setAnswer((previous) => ({ ...previous, data: { ...previous.data, [id]: result.data.files[0] } }));
      refreshStatus();
      return null;
    }

    return h("section", { ref: section, className: "stash-automation-scene" },
      h("h5", null, "Subtitles"),
      !answer && h(Loading),
      answer?.problem && h(Problem, { result: answer.problem }),
      answer?.data && h("ul", { className: "stash-automation-jobs" }, files.map((file) =>
        h(FileState, { key: file.id, file, record: answer.data[file.id], enabled: answer.enabled, update }))));
  }

  // Register each part on its own, so that a change in Stash can only break that part.

  function register(name, action) {
    try {
      action();
    } catch (error) {
      console.error(`[stash-automation] Could not add the ${name}`, error);
    }
  }

  register("page", () => PluginApi.register.route(PAGE_PATH, Page));
  register("top bar icon", () => PluginApi.patch.before("MainNavBar.UtilityItems", (props) =>
    [{ ...props, children: h(React.Fragment, null, h(TopBarButton), props.children) }]));
  register("scene section", () => PluginApi.patch.after("SceneFileInfoPanel", (props, ...rest) => {
    const original = rest[rest.length - 1];
    const files = props.scene?.files;
    if (!files?.length) return original;
    // The key starts a new section for each scene, so that a late answer cannot show on another one.
    const key = `${props.scene.id}:${files.map((file) => file.id).join(",")}`;
    return h(React.Fragment, null, original, h(SceneSubtitles, { key, files }));
  }));
})();
