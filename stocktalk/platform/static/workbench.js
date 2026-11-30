"use strict";
(() => {
    function query(selector, root = document) {
        const result = root.querySelector(selector);
        if (!result)
            throw new Error(`Missing interface element: ${selector}`);
        return result;
    }
    const $ = query;
    const formField = (form, name) => {
        const field = form.elements.namedItem(name);
        if (!(field instanceof HTMLInputElement) && !(field instanceof HTMLSelectElement))
            throw new Error('Missing form field');
        return field;
    };
    const checked = (form, name) => formField(form, name).checked;
    const message = (error) => error instanceof Error ? error.message : '请求失败';
    const desktop = document.body.dataset.desktop === "true";
    if (desktop)
        document.addEventListener("click", event => {
            const anchor = event.target instanceof Element ? event.target.closest("a") : null;
            if (anchor && new URL(anchor.href, location.href).origin !== location.origin) {
                event.preventDefault();
                window.open(anchor.href, "_blank", "noopener,noreferrer");
            }
        });
    const csrf = $('meta[name="csrf-token"]').content;
    let selected = null, offset = 0, busy = false, pendingKey = null;
    let currentPane = "overview";
    const statusNames = { queued: "排队中", running: "生成中", succeeded: "待审阅", failed: "失败", interrupted: "已中断", pending: "等待发布", submitting: "发布中", action_required: "需要本机操作", outcome_unknown: "结果待核对" };
    const humanError = (error) => error ? (error.message || error.code || "未知错误") : "";
    const localTime = (iso) => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false }); };
    function notice(message, kind = "info") {
        const text = message;
        // 弹窗是 top layer，主页面的提示条会被盖住；两处同时写，弹窗内操作也看得到反馈。
        const isError = kind === "error" || /^[A-Z_]{3,} · /.test(text) || /失败|不可用|未安装|被拒绝|超时/.test(text);
        // 三个弹窗都是 top layer，主页面提示条会被盖住；所有提示位同步写。
        for (const target of [$("#notice"), $("#dialog-notice"), $("#create-notice")]) {
            target.textContent = text;
            target.hidden = !text;
            target.classList.toggle("error", isError);
        }
    }
    async function api(path, data, key) {
        const response = await fetch(path, { method: data === undefined ? "GET" : "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, ...(key ? { "Idempotency-Key": key } : {}) }, ...(data === undefined ? {} : { body: JSON.stringify(data) }) });
        const result = await response.json();
        if (!response.ok)
            throw new Error(`${result.error?.code || response.status} · ${result.error?.message || "请求失败"}`);
        return result;
    }
    const textNode = (tag, text, cls) => { const e = document.createElement(tag); e.textContent = text; if (cls)
        e.className = cls; return e; };
    // ── 工作区导航：一屏一件事，默认落在任务处置 ──────────────────────────
    const viewCopy = {
        tasks: { eyebrow: "任务工作台", title: "先看结果，再决定下一步", sub: "失败的任务直接给出处置动作；成功任务在这里审阅与发布。" },
        channels: { eyebrow: "发布准备", title: "渠道就绪，再谈发布", sub: "切换账号、查看登录态；未就绪的渠道点开就能按步骤处理。" },
    };
    function setView(view) {
        for (const section of document.querySelectorAll(".view"))
            section.hidden = section.dataset.view !== view;
        for (const tab of document.querySelectorAll(".view-tab")) {
            const active = tab.dataset.view === view;
            tab.classList.toggle("active", active);
            tab.setAttribute("aria-selected", String(active));
        }
        const copy = viewCopy[view] || viewCopy.tasks;
        $("#view-eyebrow").textContent = copy.eyebrow;
        $("#view-title").textContent = copy.title;
        $("#view-subtitle").textContent = copy.sub + (desktop ? " 桌面可生成与审阅，发布仍请用 Web。" : "");
        if (view !== "tasks" && $("#task-dialog").open)
            $("#task-dialog").close();
    }
    for (const tab of document.querySelectorAll(".view-tab"))
        tab.onclick = () => setView(tab.dataset.view || "tasks");
    // ── 弹窗：点遮罩 / Esc / 关闭按钮都能退出；详情内用分页避免长卷 ──────────
    function setPane(pane) {
        currentPane = pane;
        for (const section of $("#task-body").querySelectorAll(".detail-pane"))
            section.hidden = section.dataset.pane !== pane;
        for (const tab of document.querySelectorAll(".dialog-tab")) {
            const active = tab.dataset.pane === pane;
            tab.classList.toggle("active", active);
            tab.setAttribute("aria-selected", String(active));
        }
    }
    for (const tab of document.querySelectorAll(".dialog-tab"))
        tab.onclick = () => setPane(tab.dataset.pane || "overview");
    $("#close-task").onclick = () => $("#task-dialog").close();
    $("#close-create").onclick = () => $("#create-dialog").close();
    for (const dialog of [$("#task-dialog"), $("#filter-dialog"), $("#guide-dialog"), $("#create-dialog")])
        dialog.addEventListener("click", event => { if (event.target === dialog)
            dialog.close(); });
    for (const button of document.querySelectorAll(".js-open-create"))
        button.onclick = () => $("#create-dialog").showModal();
    $("#open-filters").onclick = () => $("#filter-dialog").showModal();
    $("#close-filters").onclick = () => $("#filter-dialog").close();
    $("#cancel-filters").onclick = () => $("#filter-dialog").close();
    $("#open-guide").onclick = () => $("#guide-dialog").showModal();
    $("#close-guide").onclick = () => $("#guide-dialog").close();
    $("#guide-ok").onclick = () => $("#guide-dialog").close();
    function updateFilterDot() {
        const active = [...new FormData($("#filter-form"))].some(([, v]) => String(v) !== "");
        $("#filter-dot").hidden = !active;
    }
    $("#clear-filters").onclick = () => {
        $("#filter-form").reset();
        $("#quick-search").value = "";
        offset = 0;
        updateFilterDot();
        list().catch(e => notice(message(e)));
        $("#filter-dialog").close();
    };
    $("#quick-search").onkeydown = e => { if (e.key === "Enter") {
        e.preventDefault();
        e.target.blur();
    } };
    $("#quick-search").onchange = e => {
        formField($("#filter-form"), "stock").value = e.target.value.trim();
        offset = 0;
        updateFilterDot();
        list().catch(e => notice(message(e)));
    };
    async function loadTypes() {
        const result = await api("/api/types");
        for (const t of result.types) {
            if (t.status === "enabled")
                $("#type").append(new Option(t.display_name, t.id));
            $("#filter-type").append(new Option(t.display_name + (t.status === "disabled" ? "（已停用）" : ""), t.id));
        }
        $("#type").options[0].text = "选择类型";
        const first = result.types.find(t => t.status === "enabled")?.id || "";
        $("#type").value = first;
        $("#type").onchange = () => loadParams($("#type").value).catch(e => notice(message(e)));
        await loadParams(first);
        if (Object.keys(result.diagnostics).length)
            notice("部分类型声明无效，请检查服务配置：" + Object.keys(result.diagnostics).join("、"));
    }
    async function loadParams(typeId) {
        const area = $("#param-fields");
        if (!typeId) {
            area.replaceChildren(textNode("p", "没有可用的视频类型。", "hint"));
            return;
        }
        try {
            const result = await api("/api/params?type_id=" + encodeURIComponent(typeId));
            area.replaceChildren();
            for (const spec of result.params) {
                const label = textNode("label", "", "param-field");
                const title = textNode("span", spec.label);
                if (spec.help) {
                    const mark = textNode("span", "?", "help-mark");
                    mark.tabIndex = 0;
                    title.append(mark);
                    label.append(textNode("small", spec.help, "param-help"));
                }
                label.append(title);
                let control;
                if (spec.kind === "select") {
                    const select = document.createElement("select");
                    for (const choice of spec.choices || [])
                        select.append(new Option(choice.label, choice.value));
                    select.value = String(spec.value ?? "");
                    control = select;
                }
                else if (spec.kind === "checkbox") {
                    const input = document.createElement("input");
                    input.type = "checkbox";
                    input.checked = Boolean(spec.value);
                    control = input;
                }
                else if (spec.kind === "number") {
                    const input = document.createElement("input");
                    input.type = "number";
                    input.min = String(spec.min);
                    input.max = String(spec.max);
                    input.step = "1";
                    input.value = String(spec.value ?? spec.min);
                    control = input;
                }
                else {
                    const textarea = document.createElement("textarea");
                    textarea.rows = 3;
                    textarea.maxLength = spec.max_length || 2000;
                    textarea.value = String(spec.value ?? "");
                    control = textarea;
                }
                control.name = "param_" + spec.name;
                const bound = spec.kind === "number" ? `${spec.min}–${spec.max}` : (spec.kind === "text" ? `最多 ${spec.max_length} 字` : "");
                if (bound)
                    label.append(textNode("small", bound));
                label.append(control);
                area.append(label);
            }
        }
        catch (e) {
            area.replaceChildren(textNode("p", "参数读取失败：" + message(e), "hint"));
        }
    }
    async function loadModels() {
        $("#generate").disabled = true;
        $("#model").replaceChildren(new Option("正在获取 oneapi 清单…", ""));
        try {
            const result = await api("/api/models");
            $("#model").replaceChildren(new Option("选择对话模型", ""));
            for (const m of result.models)
                $("#model").append(new Option(m.id, m.id));
            $("#model").value = result.default || result.models[0]?.id || "";
            $("#generate").disabled = !result.models.length;
            notice(result.models.length ? "" : "oneapi 暂无可用对话模型，请检查网关分组配置。");
        }
        catch (e) {
            $("#model").replaceChildren(new Option("模型清单不可用", ""));
            notice(message(e));
        }
    }
    // ── 渠道：账号切换 + 未就绪向导 ────────────────────────────────────
    let channels = [];
    const stateNames = { ready: "可发布", action_required: "待登录", unknown: "待核对", unchecked: "未检查", unavailable: "未就绪" };
    const accountKey = (id) => "stocktalk.account." + id;
    const chosenAccount = (channel) => localStorage.getItem(accountKey(channel.id)) || channel.account || "default";
    let wizardChannel = null;
    function openWizard(channel) {
        wizardChannel = channel;
        const account = chosenAccount(channel);
        $("#wizard-title").textContent = channel.label;
        $("#wizard-state").textContent = `${stateNames[channel.state] || channel.state} · 当前账号 ${account}`;
        $("#wizard-state").dataset.state = channel.state;
        $("#wizard-summary").textContent = channel.next_action || channel.message;
        // 多账户必须显式带 --account，否则 sau 登录写进 default，切换了也白切。
        $("#wizard-command").textContent = account && account !== "default"
            ? `sau ${channel.id} login --account ${account}`
            : (channel.login_command || `sau ${channel.id} login`);
        $("#channel-wizard").showModal();
    }
    async function checkChannels() {
        const button = $("#check-channels");
        button.disabled = true;
        button.textContent = "检查中…";
        try {
            notice("");
            await api("/api/preflight", { platforms: channels.map(c => c.id) });
            await loadChannels();
        }
        catch (e) {
            notice(message(e));
            await loadChannels();
        }
        finally {
            button.disabled = false;
            button.textContent = "检查登录状态";
        }
    }
    async function loadChannels() {
        const result = await api("/api/publish/status");
        channels = result.platforms;
        const area = $("#channel-list");
        area.replaceChildren();
        const ready = channels.filter(c => c.state === "ready").length;
        $("#channels-summary").textContent = `已就绪 ${ready}/${channels.length} 个渠道 · 点卡片可切换账号或按步骤完成登录`;
        const count = $("#channel-count");
        count.textContent = String(ready);
        count.hidden = false;
        if (!result.tool_ready)
            area.append(textNode("p", "发布工具未安装：请先在发布主机配置外置 SAU。下方卡片可查看具体命令。", "hint"));
        for (const channel of channels) {
            const card = textNode("div", "", "channel");
            card.dataset.state = channel.state;
            card.setAttribute("role", "button");
            card.tabIndex = 0;
            card.append(textNode("strong", channel.label), textNode("span", stateNames[channel.state] || channel.state, "badge"));
            card.append(textNode("small", channel.message));
            const accountRow = textNode("div", "", "channel-account");
            accountRow.append(textNode("span", "账号"));
            const select = document.createElement("select");
            for (const name of channel.accounts)
                select.append(new Option(name, name));
            select.value = chosenAccount(channel);
            select.onchange = () => {
                localStorage.setItem(accountKey(channel.id), select.value);
                const form = document.querySelector(".publish-form");
                if (form && formField(form, "platform").value === channel.id)
                    formField(form, "account").value = select.value;
                notice(`${channel.label} 已切换到账号 ${select.value}，发布时会使用这个账号。`);
            };
            select.onclick = (e) => e.stopPropagation();
            accountRow.append(select);
            card.append(accountRow);
            card.onclick = (e) => { if (e.target instanceof HTMLSelectElement)
                return; openWizard(channel); };
            card.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                openWizard(channel);
            } };
            area.append(card);
        }
        const form = document.querySelector(".publish-form");
        if (form) {
            const select = formField(form, "account");
            const chosen = select.value;
            select.replaceChildren(new Option("默认账号", ""));
            const active = channels.find(c => c.id === formField(form, "platform").value);
            for (const name of active?.accounts || [])
                select.append(new Option(name, name));
            select.value = active ? (chosen && active.accounts.includes(chosen) ? chosen : chosenAccount(active)) : chosen;
        }
        if (wizardChannel) {
            const refreshed = channels.find(c => c.id === wizardChannel?.id);
            if (refreshed) {
                wizardChannel = refreshed;
                openWizard(refreshed);
            }
        }
    }
    $("#copy-command").onclick = async () => {
        const command = $("#wizard-command").textContent;
        try {
            await navigator.clipboard.writeText(command);
            notice(`已复制：${command}`);
        }
        catch (e) {
            notice("复制失败，请手动选中命令复制。");
        }
    };
    $("#wizard-recheck").onclick = () => checkChannels().catch(e => notice(message(e)));
    function updateStats(tasks) {
        const count = (states) => tasks.filter(t => states.includes(t.status)).length;
        const values = {
            attention: count(["failed", "interrupted", "action_required", "outcome_unknown"]),
            review: count(["succeeded"]),
            active: count(["running", "queued", "pending", "submitting"]),
            total: tasks.length,
        };
        for (const card of $("#task-stats").querySelectorAll(".stat")) {
            const value = card.querySelector(".stat-value");
            if (value)
                value.textContent = String(values[card.dataset.kind || ""] ?? 0);
            card.classList.toggle("has-value", (values[card.dataset.kind || ""] ?? 0) > 0);
        }
    }
    async function list() {
        const filters = new URLSearchParams([...new FormData($("#filter-form"))].map(([k, v]) => [k, String(v)]));
        for (const [key, value] of [...filters])
            if (!value)
                filters.delete(key);
        if (filters.has("until"))
            filters.set("until", filters.get("until") + "T23:59:59.999Z");
        filters.set("limit", "20");
        filters.set("offset", String(offset));
        const statFilters = new URLSearchParams(filters);
        statFilters.set("limit", "100");
        statFilters.delete("offset");
        const [result, summary] = await Promise.all([
            api("/api/tasks?" + filters),
            api("/api/tasks?" + statFilters),
        ]);
        updateStats(summary.tasks);
        const area = $("#task-list");
        area.replaceChildren();
        const priority = { failed: 0, interrupted: 1, action_required: 2, outcome_unknown: 3, running: 4, queued: 5, succeeded: 6, pending: 7 };
        const tasks = [...result.tasks].sort((a, b) => (priority[a.status] ?? 9) - (priority[b.status] ?? 9));
        const head = textNode("div", "", "task-head");
        for (const label of ["股票 / 方案", "当前阶段", "状态", "创建时间", ""])
            head.append(textNode("span", label));
        area.append(head);
        if (!tasks.length)
            area.append(textNode("p", "没有符合条件的任务。切到「生成」页创建一条视频，或清空筛选条件。", "placeholder"));
        for (const task of tasks) {
            const button = document.createElement("button");
            button.className = "task-row" + (selected === task.id ? " selected" : "");
            button.dataset.status = task.status;
            const stock = textNode("span", "", "cell-stock");
            stock.append(textNode("strong", task.stock), textNode("small", `${task.type_id} · ${task.model}`));
            const status = textNode("span", "", "cell-status");
            status.append(textNode("span", statusNames[task.status] || task.status, "badge"));
            button.append(stock, textNode("span", task.stage, "cell-stage"), status, textNode("span", localTime(task.created_at), "cell-time"), textNode("span", "›", "cell-arrow"));
            button.addEventListener("click", () => open(task.id));
            area.append(button);
        }
        $("#page-number").textContent = String(offset / 20 + 1);
        $("#previous").disabled = offset === 0;
        $("#next").disabled = result.tasks.length < 20;
    }
    async function retryTask(id, acknowledge) {
        try {
            const result = await api(`/api/tasks/${id}/retry`, acknowledge ? { acknowledge_unknown: true } : {});
            notice(`已创建重试任务，原任务保留供对照。`);
            offset = 0;
            await list();
            await open(result.id);
        }
        catch (e) {
            notice(message(e));
        }
    }
    async function open(id) {
        selected = id;
        location.hash = id;
        const [task, pubs, diagnosis] = await Promise.all([
            api("/api/tasks/" + id),
            api("/api/tasks/" + id + "/publications"),
            api("/api/tasks/" + id + "/diagnosis"),
        ]);
        const fragment = $("#detail-template").content.cloneNode(true);
        function d(s) { return query(s, fragment); }
        d(".detail-title").textContent = task.result?.stock_name || task.stock;
        const statusText = statusNames[task.status] || task.status;
        d(".detail-status").textContent = statusText;
        $("#dialog-bar-status").textContent = statusText;
        $("#dialog-bar-status").dataset.status = task.status;
        d(".detail-id").textContent = `任务 ${task.id} · ${localTime(task.created_at)}`;
        // 失败任务由下方的处置卡统一表达，避免同一条错误重复出现两次。
        if (task.error && !["failed", "interrupted"].includes(task.status)) {
            d(".detail-error").hidden = false;
            d(".detail-error").textContent = humanError(task.error);
        }
        const card = d(".failure-card");
        if (["failed", "interrupted"].includes(task.status) && diagnosis.title) {
            card.hidden = false;
            d(".failure-title").textContent = diagnosis.title;
            d(".failure-summary").textContent = diagnosis.summary;
            const listEl = d(".failure-actions");
            listEl.replaceChildren();
            for (const action of diagnosis.actions)
                listEl.append(textNode("li", action));
            const plain = d(".retry-task"), ack = d(".acknowledge-retry");
            plain.hidden = !diagnosis.retryable || diagnosis.require_ack;
            ack.hidden = !diagnosis.retryable || !diagnosis.require_ack;
            plain.onclick = () => retryTask(id, false);
            ack.onclick = () => retryTask(id, true);
            d(".failure-note").textContent = diagnosis.require_ack
                ? "重试会创建一条新任务，原任务保留。重试前请确认没有重复产物。"
                : "重试会创建一条参数相同的新任务，原任务保留供对照。";
        }
        const script = task.result?.approved_script;
        for (const turn of script?.turns || []) {
            const p = textNode("p", "");
            p.append(textNode("b", (turn.character_name || turn.speaker) + "："), document.createTextNode(turn.line));
            d(".script").append(p);
        }
        if (!script)
            d(".script").textContent = task.status === "running" ? "正在生成脚本与媒体，请稍候…" : "暂无可审阅脚本。";
        const paramNames = { arc: "骨架", duration_minutes: "时长", max_line_chars: "单轮字数", message: "本期侧重", canvas: "画幅", risk_exchange: "风险口播", news_limit: "资讯" };
        const chosen = task.params || {};
        const summary = Object.keys(chosen).length ? Object.entries(chosen).map(([key, value]) => `${paramNames[key] || key} ${typeof value === "boolean" ? (value ? "开" : "关") : value}`).join(" · ") : "全部使用默认值";
        for (const [key, value] of [["视频类型", task.type_id], ["对话模型", task.model], ["画幅", task.result?.canvas || "等待生成"], ["本次参数", summary], ["当前阶段", task.stage]])
            d(".metadata").append(textNode("dt", key), textNode("dd", value || ""));
        for (const artifact of task.artifacts) {
            const url = `/api/tasks/${id}/artifacts/${artifact.id}`;
            const a = textNode("a", artifact.name);
            a.href = url;
            a.download = artifact.name;
            d(".artifacts").append(a);
            if (artifact.kind === "mp4" && d("video").hidden) {
                d("video").src = url;
                d("video").hidden = false;
            }
            if (artifact.kind === "png" && d("img").hidden) {
                d("img").src = url;
                d("img").hidden = false;
            }
        }
        if (!pubs.publications.length)
            d(".reports").append(textNode("p", "尚未发布。先审阅成片，再确认目标平台。", "hint"));
        for (const p of pubs.publications) {
            const report = textNode("div", `${p.platform} · ${p.status === "succeeded" ? "已发布" : statusNames[p.status] || p.status} · ${p.report?.message || "等待执行"}`, "report");
            if (!desktop && ["failed", "action_required"].includes(p.status)) {
                const b = textNode("button", "补发此平台", "text-button");
                b.onclick = () => submitPublication(id, p.platform, p.id);
                report.append(b);
            }
            d(".reports").append(report);
        }
        if (!desktop) {
            const form = d(".publish-form");
            const canPublish = task.status === "succeeded";
            form.hidden = false;
            form.classList.toggle("locked", !canPublish);
            form.querySelectorAll("input,select,button").forEach(el => { el.disabled = !canPublish; });
            d(".publish-hint").textContent = canPublish ? "补发只针对明确失败的平台。结果未知时请先核对远端，禁止重复提交。" : "成片生成成功后才能发布；这里先展示渠道与账号，方便提前准备。";
            const platformSelect = formField(form, "platform");
            const syncAccount = () => { const select = formField(form, "account"); const chosen = select.value; const active = channels.find(c => c.id === platformSelect.value); select.replaceChildren(new Option("默认账号", "")); for (const name of active?.accounts || [])
                select.append(new Option(name, name)); select.value = active ? (chosen && active.accounts.includes(chosen) ? chosen : chosenAccount(active)) : chosen; };
            platformSelect.onchange = syncAccount;
            syncAccount();
            form.onsubmit = e => { e.preventDefault(); submitPublication(id, formField(form, "platform").value); };
            d(".preflight").onclick = async () => { try {
                const r = await api("/api/preflight", { platforms: [formField(form, "platform").value] });
                await loadChannels();
                notice(Object.values(r.platforms).map(p => p.message).join("；"));
            }
            catch (e) {
                notice(message(e));
            } };
        }
        // 轮询重建详情时不要打断正在填写的发布表单或正在播放的视频。
        const body = $("#task-body");
        const prior = body.querySelector(".publish-form");
        if (prior && body.dataset.task === id && !desktop) {
            for (const name of ["platform", "schedule", "account"])
                formField(d(".publish-form"), name).value = formField(prior, name).value;
            for (const name of ["ai", "reviewed"])
                formField(d(".publish-form"), name).checked = checked(prior, name);
        }
        body.dataset.task = id;
        body.dataset.status = task.status;
        body.dataset.publications = JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
        body.replaceChildren(fragment);
        setPane(currentPane);
        if (!$("#task-dialog").open)
            $("#task-dialog").showModal();
    }
    async function submitPublication(id, platform, retryOf) {
        const form = $(".publish-form");
        if (!form.reportValidity())
            return;
        try {
            await api(`/api/tasks/${id}/publications`, { platform, account: formField(form, "account").value || undefined, schedule: formField(form, "schedule").value, ai_declaration: checked(form, "ai"), reviewed: checked(form, "reviewed"), ...(retryOf ? { retry_of: retryOf } : {}) });
            notice("发布已入队。请查看报告；结果未知时请先核对远端。");
            await open(id);
        }
        catch (e) {
            notice(message(e));
        }
    }
    $("#create-form").onsubmit = async (e) => {
        e.preventDefault();
        if (busy)
            return;
        busy = true;
        $("#generate").disabled = true;
        try {
            const form = $("#create-form");
            if (!form.reportValidity())
                return;
            const raw = Object.fromEntries(new FormData(form));
            const data = { stock: raw.stock, type_id: raw.type_id, model: raw.model };
            const params = {};
            for (const [key, value] of Object.entries(raw))
                if (key.startsWith("param_") && value !== "")
                    params[key.slice(6)] = value;
            for (const box of form.querySelectorAll('input[type="checkbox"][name^="param_"]'))
                params[box.name.slice(6)] = box.checked;
            for (const key of ["duration_minutes", "max_line_chars", "news_limit"])
                if (key in params)
                    params[key] = Number(params[key]);
            data.params = params;
            const fingerprint = JSON.stringify(data);
            if (!pendingKey || pendingKey.fingerprint !== fingerprint)
                pendingKey = { fingerprint, key: crypto.randomUUID() };
            const task = await api("/api/tasks", data, pendingKey.key);
            notice("任务已入队，生成完成后可审阅成片。");
            offset = 0;
            await list();
            $("#create-dialog").close();
            setView("tasks");
            currentPane = "overview";
            await open(task.id);
            pendingKey = null;
        }
        catch (e) {
            notice(message(e));
        }
        finally {
            busy = false;
            $("#generate").disabled = false;
        }
    };
    $("#refresh-models").onclick = loadModels;
    $("#filter-form").onsubmit = e => { e.preventDefault(); $("#quick-search").value = formField($("#filter-form"), "stock").value; offset = 0; updateFilterDot(); list().catch(e => notice(message(e))); $("#filter-dialog").close(); };
    $("#refresh").onclick = () => Promise.all([list(), loadChannels(), $("#task-dialog").open && selected ? open(selected) : Promise.resolve()]).catch(e => notice(message(e)));
    $("#check-channels").onclick = () => checkChannels().catch(e => notice(message(e)));
    $("#previous").onclick = () => { offset = Math.max(0, offset - 20); list().catch(e => notice(message(e))); };
    $("#next").onclick = () => { offset += 20; list().catch(e => notice(message(e))); };
    setView("tasks");
    Promise.all([loadTypes(), loadModels(), loadChannels(), list()]).then(() => { if (location.hash.length > 1)
        return open(location.hash.slice(1)); }).catch(e => notice(message(e)));
    window.addEventListener("hashchange", () => { const id = location.hash.slice(1); if (id && id !== selected)
        open(id).catch(e => notice(message(e))); });
    setInterval(async () => {
        if (document.hidden)
            return;
        try {
            await list();
            const dialog = $("#task-dialog");
            if (!dialog.open || !selected)
                return;
            const t = await api("/api/tasks/" + selected);
            const pubs = await api("/api/tasks/" + selected + "/publications");
            const body = $("#task-body");
            const changed = body.dataset.status !== t.status || body.dataset.publications !== JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
            const needsMedia = !body.querySelector("video") && !body.querySelector(".placeholder");
            if (changed || needsMedia)
                await open(selected);
            body.dataset.status = t.status;
        }
        catch (e) {
            notice(message(e));
        }
    }, 2500);
})();
