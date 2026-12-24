// Shows the Stash Automation sidecar's status in the top bar, on its own page, and in File Info.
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
  const status = { result: null, pending: null, listeners: new Set(), viewers: 0 };

  function refreshStatus() {
    status.pending ??= ask({ operation: "status" }).then((result) => {
      status.result = result;
      status.pending = null;
      status.listeners.forEach((listener) => listener(result));
    });
    return status.pending;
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
    if (subtitles.current) return `Working on ${fileName(subtitles.current.path)}`;
    if (subtitles.hold_until) return `Waiting for Subgen until ${time(subtitles.hold_until * 1000)}`;
    return "Idle";
  }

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

  function StatusFacts({ data }) {
    const { counts } = data.subtitles;
    const fact = (name, value) => h("div", { key: name }, h("dt", null, name), h("dd", null, value));
    return h(React.Fragment, null,
      data.health && h("p", { className: "stash-automation-problem", role: "alert" }, data.health),
      h("dl", { className: "stash-automation-facts" },
        fact("Subtitles", subtitleActivity(data)),
        data.enabled && fact("Waiting", counts.pending),
        data.enabled && fact("Failed", counts.failed)));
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
      !result ? h(Loading) : result.ok ? h(StatusFacts, { data: result.data }) : h(Problem, { result }),
      h(Link, { to: PAGE_PATH, className: "btn btn-secondary btn-sm btn-block", onClick: close }, "Open queue"));
  }

  function Icon() {
    // A page of subtitles: a frame with two lines of text.
    return h("svg", { viewBox: "0 0 24 24", width: "1.25em", height: "1.25em", fill: "none", stroke: "currentColor",
      strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true },
    h("rect", { x: 2, y: 4, width: 20, height: 16, rx: 3 }),
    h("path", { d: "M6 12h5M14 12h4M6 16h8M17 16h1" }));
  }

  function TopBarButton() {
    const result = useStatus();
    const [show, setShow] = React.useState(false);
    const [placement, setPlacement] = React.useState("bottom");
    const close = React.useCallback(() => setShow(false), []);
    // Stash moves the bar to the bottom of the screen on phones.
    const place = (event) => setPlacement(event.currentTarget.getBoundingClientRect().top > window.innerHeight / 2 ? "top" : "bottom");
    const id = React.useMemo(() => `stash-automation-panel-${Math.random().toString(36).slice(2)}`, []);
    const { label, attention } = summarize(result);
    const failed = result?.ok && result.data.enabled ? result.data.subtitles.counts.failed : 0;
    const title = `Stash Automation: ${label}${failed ? `, ${failed} failed` : ""}`;
    const panel = h(Popover, { id, className: "stash-automation-popover" }, h(Popover.Content, null, h(PanelBody, { close })));
    return h(OverlayTrigger, { trigger: "click", placement, rootClose: true, show, onToggle: setShow, overlay: panel },
      h(Button, { className: "nav-utility minimal stash-automation-button", title, "aria-label": title, "aria-expanded": show, onClick: place },
        h(Icon), attention && h("span", { className: "stash-automation-dot" })));
  }

  // Queue page

  function JobRow({ job, sceneId }) {
    const name = fileName(job.path);
    return h("li", null,
      h("div", { className: "stash-automation-name", title: job.path }, sceneId ? h(Link, { to: `/scenes/${sceneId}` }, name) : name),
      h("div", { className: "stash-automation-result" },
        describeJob(job),
        job.caption_written_at && h("span", { className: "text-muted" }, ` · subtitle added ${day(job.caption_written_at)}`),
        job.last_error &&
          h("details", null, h("summary", null, "Details"), h("code", null, job.last_error))));
  }

  function QueuePage() {
    const result = useLiveStatus();
    const history = useHistory();
    const query = new URLSearchParams(useLocation().search);
    const state = FILTERS.includes(query.get("state")) ? query.get("state") : "pending";
    const page = Math.max(1, parseInt(query.get("page"), 10) || 1);
    const [list, setList] = React.useState(null);
    const latest = React.useRef(0);
    // Reload the list when the queue changes, not on every status check.
    const version = result?.ok ? JSON.stringify([result.data.subtitles.counts, result.data.subtitles.current]) : result?.error;

    React.useEffect(() => setList(null), [state, page]);
    React.useEffect(() => {
      if (!result) return;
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
    }, [state, page, version]);

    const show = (nextState, nextPage) => history.push(`${PAGE_PATH}?state=${nextState}&page=${nextPage}`);
    const counts = result?.ok ? result.data.subtitles.counts : {};
    const total = list?.answer.ok ? list.answer.data.total : 0;
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

    let content;
    if (!list) content = h(Loading);
    else if (!list.answer.ok) content = h(Problem, { result: list.answer });
    else if (!list.answer.data.jobs.length) {
      content = h("p", { className: "text-muted" }, page > 1 ? "Nothing on this page." : "Nothing here.");
    } else {
      content = h("ul", { className: "stash-automation-jobs" }, list.answer.data.jobs.map((job) =>
        h(JobRow, { key: job.file_id, job, sceneId: list.scenes[job.file_id] })));
    }

    return h("div", { className: "stash-automation-page" },
      h("div", { className: "stash-automation-heading" }, h("h2", null, "Stash Automation"), h(StatusLabel, { result }),
        result?.ok && h("span", { className: "text-muted" }, `Version ${result.data.version}`)),
      result && !result.ok ? h(Problem, { result }) : result && !result.data.enabled ? h(StatusFacts, { data: result.data }) : h(React.Fragment, null,
        result && h(StatusFacts, { data: result.data }),
        h("h3", null, "Subtitle queue"),
        h("div", { className: "stash-automation-filters", role: "group", "aria-label": "Show" }, FILTERS.map((name) =>
          h(Button, { key: name, size: "sm", variant: name === state ? "primary" : "secondary", "aria-pressed": name === state,
            onClick: () => show(name, 1) }, STATES[name], counts[name] !== undefined && ` ${counts[name]}`))),
        content,
        (pages > 1 || page > 1) && h("div", { className: "stash-automation-pages" },
          h(ButtonGroup, null,
            h(Button, { variant: "secondary", disabled: page <= 1, onClick: () => show(state, Math.min(page - 1, pages)) }, "Previous"),
            h(Button, { variant: "secondary", disabled: page >= pages, onClick: () => show(state, page + 1) }, "Next")),
          h("span", null, `Page ${page} of ${pages}`))));
  }

  // Scene section

  function FileState({ file, record, enabled }) {
    let lines;
    if (record?.captions?.length) lines = record.captions.map(describeCaption);
    else if (!enabled) lines = ["Subtitles are turned off in Stash Automation"];
    else if (!record || record.state === "not_monitored") lines = ["Not monitored by Stash Automation"];
    else if (record.state === "finished") lines = ["No subtitle from Stash Automation"];
    else lines = [describeJob(record)];
    return h("li", null,
      h("div", { className: "stash-automation-name", title: file.path }, fileName(file.path)),
      h("div", { className: "stash-automation-result" }, lines.map((line, index) => h("div", { key: index }, line)),
        enabled && !record?.captions?.length && record?.last_error &&
          h("details", null, h("summary", null, "Details"), h("code", null, record.last_error))));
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

    React.useEffect(() => {
      if (!open) return;
      let current = true;
      askFiles(files.map((file) => file.id)).then((result) => current && setAnswer(result));
      return () => {
        current = false;
      };
    }, [open]);

    return h("section", { ref: section, className: "stash-automation-scene" },
      h("h5", null, "Subtitles"),
      !answer ? h(Loading) : !answer.ok ? h(Problem, { result: answer })
        : h("ul", { className: "stash-automation-jobs" }, files.map((file) =>
          h(FileState, { key: file.id, file, record: answer.data[file.id], enabled: answer.enabled }))));
  }

  // Register each part on its own, so that a change in Stash can only break that part.

  function register(name, action) {
    try {
      action();
    } catch (error) {
      console.error(`[stash-automation] Could not add the ${name}`, error);
    }
  }

  register("queue page", () => PluginApi.register.route(PAGE_PATH, QueuePage));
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
