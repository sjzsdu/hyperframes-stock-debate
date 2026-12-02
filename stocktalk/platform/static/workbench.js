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
    // 参数标签与类型由 /api/params 下发：详情弹窗的摘要、提交时的类型转换都复用它们，
    // 以后增减参数不必再来前端改两处硬编码映射。
    let paramLabels = {}, paramKinds = {};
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
    async function apiDelete(path) {
        const response = await fetch(path, { method: "DELETE", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf } });
        const result = await response.json();
        if (!response.ok)
            throw new Error(`${result.error?.code || response.status} · ${result.error?.message || "请求失败"}`);
        return result;
    }
    const textNode = (tag, text, cls) => { const e = document.createElement(tag); e.textContent = text; if (cls)
        e.className = cls; return e; };
    const generationSteps = [
        ["market", "获取行情", "正在读取个股行情与公司资料。"],
        ["dialogue", "创作脚本", "正在组织观点、生成视频脚本，模型响应需要一些时间。"],
        ["compliance", "检查内容", "正在检查脚本内容与合规要求。"],
        ["tts", "合成配音", "正在逐段生成语音，长脚本会花更多时间。"],
        ["build", "编排画面", "正在组合字幕、声音与画面。"],
        ["render", "渲染视频", "正在渲染视频与封面，耗时取决于视频长度和本机性能。"],
        ["validate", "校验成片", "正在检查音视频并保存产物，完成后即可审阅。"],
    ];
    const stageName = (stage) => generationSteps.find(step => step[0] === stage)?.[1]
        || { queued: "等待开始", generation: "准备生成", review: "等待审阅", failed: "生成失败", interrupted: "执行中断" }[stage] || "处理中";
    const secondsSince = (iso, end = Date.now()) => iso ? Math.max(0, Math.floor((end - Date.parse(iso)) / 1000)) || 0 : 0;
    const duration = (seconds) => seconds < 60 ? `${Math.floor(seconds)} 秒` : `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`;
    let progressTask = null, lastProgressSync = 0;
    function renderGeneration(root, task, fresh = true, errorText = "") {
        const panel = root.querySelector(".generation-progress");
        if (!panel)
            return;
        const active = ["queued", "running"].includes(task.status);
        panel.hidden = !active;
        if (!active)
            return;
        const q = (selector) => query(selector, panel);
        const queued = task.status === "queued", index = generationSteps.findIndex(step => step[0] === task.stage);
        const title = queued ? "视频已入队" : stageName(task.stage);
        if (q(".generation-title").textContent !== title)
            q(".generation-title").textContent = title;
        q(".generation-description").textContent = queued
            ? (task.queue_ahead ? `前面还有 ${task.queue_ahead} 个任务，本机按顺序生成。` : "等待执行器开始生成。")
            : generationSteps[index]?.[2] || "正在准备本次生成所需的资源。";
        q(".generation-elapsed").textContent = queued ? `已排队 ${duration(secondsSince(task.created_at))}`
            : task.started_at ? `已生成 ${duration(secondsSince(task.started_at))}` : "开始时间未记录";
        const reference = task.duration_reference;
        let estimate = "暂无足够的同类型、同模型耗时记录，暂时无法估算完成时间。";
        if (reference) {
            const range = `${duration(reference.low_seconds)}–${duration(reference.high_seconds)}`;
            const elapsed = secondsSince(task.started_at);
            estimate = queued ? `开始后耗时参考 ${range}（不含排队）。`
                : elapsed >= reference.high_seconds ? "已超过历史耗时范围，仍在等待当前步骤完成。"
                    : `预计还需 ${duration(Math.max(0, reference.low_seconds - elapsed))}–${duration(reference.high_seconds - elapsed)}。`;
            estimate += ` 依据最近 ${reference.samples} 条同类型、同模型成功任务，仅供参考。`;
        }
        q(".generation-estimate").textContent = estimate;
        const steps = q(".generation-steps");
        // Keep the live region stable while only elapsed time changes.
        const signature = `${task.status}:${task.stage}`;
        if (steps.dataset.stage !== signature) {
            steps.dataset.stage = signature;
            steps.replaceChildren();
            for (const [i, step] of generationSteps.entries()) {
                const li = textNode("li", "", i < index ? "done" : i === index && !queued ? "current" : "");
                if (i === index && !queued)
                    li.setAttribute("aria-current", "step");
                li.append(textNode("span", i < index ? "✓" : String(i + 1), "generation-step-number"), textNode("span", step[1]));
                steps.append(li);
            }
        }
        const slow = !queued && task.stage_started_at && secondsSince(task.stage_started_at) >= 180;
        const warning = q(".generation-warning");
        warning.hidden = !slow;
        warning.textContent = slow ? `当前阶段已持续 ${duration(secondsSince(task.stage_started_at))}。较慢不代表失败；可刷新状态，若持续无变化，请检查服务主机与生成服务。` : "";
        const sync = q(".generation-sync");
        sync.textContent = fresh ? `状态已同步 · ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`
            : `状态更新失败${errorText ? `（${errorText}）` : ""}，正在显示上次结果（${new Date(lastProgressSync).toLocaleTimeString("zh-CN", { hour12: false })}）。将自动重连，也可手动刷新。`;
        sync.classList.toggle("sync-error", !fresh);
        q(".refresh-generation").onclick = () => open(task.id).catch(e => {
            renderGeneration($("#task-body"), task, false, message(e));
            notice(message(e), "error");
        });
    }
    // ── 工作区导航：一屏一件事，默认落在任务处置 ──────────────────────────
    const viewCopy = {
        tasks: { eyebrow: "任务工作台", title: "先看结果，再决定下一步", sub: "失败的任务直接给出处置动作；成功任务在这里审阅与发布。" },
        topics: { eyebrow: "选题池", title: "先看当日新闻在聊什么，再挑一只", sub: "左侧热门榜点选个股，右侧展示它当日被哪些新闻提到；确认后再加入制作。" },
        watchlist: { eyebrow: "自选股", title: "最新收进来的股票", sub: "自动回写的条目默认隐藏；点「加入制作」只预填表单，确认后才入队。" },
        channels: { eyebrow: "发布准备", title: "渠道就绪，再谈发布", sub: "先新增运营账号，再逐账号登录渠道；顶部切换账号，未就绪的渠道点开就能按步骤处理。" },
    };
    let topicsLoaded = false, watchlistLoaded = false;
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
        tab.onclick = () => {
            const view = tab.dataset.view || "tasks";
            setView(view);
            if (view === "topics" && !topicsLoaded) {
                topicsLoaded = true;
                loadTopics().catch(e => notice(message(e)));
            }
            if (view === "watchlist" && !watchlistLoaded) {
                watchlistLoaded = true;
                loadWatchlist().catch(e => notice(message(e)));
            }
        };
    // ── 选题池：左榜单选个股，右栏展示该股当日资讯；自选单独一屏 ──────────────
    let topicItems = [], watchItems = [], selectedCode = null;
    function openFromPool(code, name) {
        formField($("#create-form"), "stock").value = code;
        notice("");
        $("#create-dialog").showModal();
        const caption = $("#create-dialog").querySelector(".dialog-caption");
        if (caption)
            caption.textContent = `新建视频 · ${name}(${code})`;
    }
    function poolRow(code, name, detail, badge, warn, onSelect) {
        const row = textNode("div", "", "topic-row");
        const cell = textNode("div", "", "topic-ident");
        cell.append(textNode("strong", name), textNode("small", `${code} · ${detail}`));
        row.append(cell);
        if (badge) {
            const mark = textNode("span", badge, "topic-badge");
            if (warn)
                mark.dataset.warn = "true";
            row.append(mark);
        }
        const button = textNode("button", "加入制作", "ghost");
        button.onclick = (event) => { event.stopPropagation(); openFromPool(code, name); };
        row.append(button);
        if (onSelect) {
            row.classList.add("selectable");
            row.tabIndex = 0;
            row.onclick = onSelect;
            row.onkeydown = (event) => { if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                onSelect();
            } };
        }
        return row;
    }
    function renderNews() {
        const area = $("#news-list");
        area.replaceChildren();
        const topic = topicItems.find(item => item.code === selectedCode);
        const add = $("#news-add");
        add.hidden = !topic;
        for (const row of document.querySelectorAll("#topic-list .topic-row"))
            row.classList.toggle("selected", !!topic && row.dataset.code === topic.code);
        if (!topic) {
            $("#news-title").textContent = "选中个股的资讯记录";
            $("#news-summary").textContent = "点左侧任一只个股，查看它当日被哪些新闻提到";
            area.append(textNode("p", "点左侧任一只个股，查看它当日被哪些新闻提到。", "placeholder"));
            return;
        }
        const headlines = topic.headlines || [];
        $("#news-title").textContent = `${topic.name || "未命名"}(${topic.code}) 的资讯记录`;
        $("#news-summary").textContent = `${headlines.length} 条 · 热度 ${topic.hot_score} · 提及 ${topic.mentions} 次`;
        add.onclick = () => openFromPool(topic.code, topic.name || "未命名");
        if (!headlines.length) {
            area.append(textNode("p", "这条个股当日没有可展示的资讯记录。", "placeholder"));
            return;
        }
        for (const news of headlines) {
            const card = textNode("article", "", "news-item");
            const meta = textNode("div", "", "news-meta");
            if (news.source)
                meta.append(textNode("span", news.source, "news-source"));
            if (news.publish_time)
                meta.append(textNode("span", localTime(news.publish_time), "news-time"));
            if (news.match_reason)
                meta.append(textNode("span", news.match_reason, "news-reason"));
            card.append(meta);
            const heading = textNode("div", "", "news-heading");
            if (/^https?:\/\//.test(news.url || "")) {
                const link = textNode("a", news.title, "news-link");
                link.href = news.url;
                link.target = "_blank";
                link.rel = "noopener noreferrer";
                heading.append(link);
            }
            else {
                heading.append(textNode("strong", news.title, "news-title-text"));
            }
            card.append(heading);
            if (news.summary)
                card.append(textNode("p", news.summary, "news-summary"));
            area.append(card);
        }
    }
    function renderWatchlist() {
        const area = $("#watchlist-list");
        area.replaceChildren();
        const showAuto = $("#show-auto").checked;
        const visible = watchItems.filter(item => showAuto || !item.auto_added);
        $("#watchlist-summary").textContent = `共 ${watchItems.length} 只 · 显示 ${visible.length} 只 · 分组「${watchItems[0]?.group || "谈股论金"}」`;
        if (!visible.length) {
            area.append(textNode("p", watchItems.length ? "当前没有手动加入的自选；勾选「显示自动加入」可看历史条目。" : "自选分组为空。", "placeholder"));
            return;
        }
        for (const item of visible) {
            const added = item.added_at ? localTime(item.added_at).slice(0, 16) : "时间未知";
            const row = poolRow(item.code, item.name || "未命名", added, item.auto_added ? "自动加入" : "人工自选", false);
            const note = row.querySelector(".topic-ident small");
            if (note && item.note)
                note.textContent += ` · ${item.note}`;
            area.append(row);
        }
    }
    async function loadWatchlist(force = false) {
        const result = await api("/api/watchlist" + (force ? "?force=1" : ""));
        watchItems = result.items || [];
        renderWatchlist();
    }
    async function loadTopics(force = false) {
        const limit = $("#topic-limit").value;
        const result = await api(`/api/topics?limit=${encodeURIComponent(limit)}` + (force ? "&force=1" : ""));
        topicItems = result.items || [];
        if (selectedCode && !topicItems.some(item => item.code === selectedCode))
            selectedCode = null;
        const area = $("#topic-list");
        area.replaceChildren();
        $("#topics-summary").textContent = topicItems.length ? `${topicItems.length} 只 · 热度取自当日标题命中与数据源关联` : "今日榜单暂无条目";
        if (!topicItems.length) {
            area.append(textNode("p", "榜单为空，请稍后刷新。", "placeholder"));
            renderNews();
            return;
        }
        if (!selectedCode)
            selectedCode = topicItems[0].code;
        for (const topic of topicItems) {
            const detail = `热度 ${topic.hot_score} · 提及 ${topic.mentions} 次`;
            const row = poolRow(topic.code, topic.name || "未命名", detail, topic.published ? `已制作 ${topic.runs} 次` : `第 ${topic.rank} 名`, topic.published, () => { selectedCode = topic.code; renderNews(); });
            row.dataset.code = topic.code;
            area.append(row);
        }
        renderNews();
    }
    $("#refresh-topics").onclick = () => loadTopics(true).catch(e => notice(message(e)));
    $("#topic-limit").onchange = () => { selectedCode = null; loadTopics().catch(e => notice(message(e))); };
    $("#refresh-watchlist").onclick = () => loadWatchlist(true).catch(e => notice(message(e)));
    $("#show-auto").onchange = renderWatchlist;
    $("#create-dialog").addEventListener("close", () => {
        const caption = $("#create-dialog").querySelector(".dialog-caption");
        if (caption)
            caption.textContent = "新建视频";
    });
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
    function currentParamValues() {
        // 切换视频类型会重拉参数并重建控件：同名参数保留用户已经填过的值，
        // 否则改一次类型就把「本期侧重」这类输入全清了，很不像人用的界面。
        const saved = {};
        $("#param-fields").querySelectorAll('[name^="param_"]').forEach(el => {
            const name = el.name.slice(6);
            if (el instanceof HTMLInputElement && el.type === "checkbox") {
                if (String(el.checked) !== el.dataset.default)
                    saved[name] = el.checked;
            }
            else if (el.value !== el.dataset.default) {
                saved[name] = el.value;
            }
        });
        return saved;
    }
    function paramField(spec, saved) {
        // 三个固定槽位：标题 / 控件 / 脚注。任何类型的参数都占满三行，
        // 网格里同一行的控件与脚注才会严丝合缝地对齐。
        const field = textNode("div", "", "param-field");
        const head = textNode("label", "", "param-head");
        head.htmlFor = "param_" + spec.name;
        head.append(textNode("span", spec.label, "param-label"));
        if (spec.help) {
            const mark = textNode("span", "?", "help-mark");
            mark.tabIndex = 0;
            head.append(mark, textNode("small", spec.help, "param-help"));
        }
        field.append(head);
        let control;
        let note = "留空使用默认值";
        if (spec.kind === "select") {
            const select = document.createElement("select");
            for (const choice of spec.choices || [])
                select.append(new Option(choice.label, choice.value));
            select.value = String(spec.value ?? "");
            control = select;
            note = "默认：" + (select.selectedOptions[0]?.text || "自动");
        }
        else if (spec.kind === "checkbox") {
            const input = document.createElement("input");
            input.type = "checkbox";
            input.checked = Boolean(spec.value);
            control = input;
            note = "默认：" + (input.checked ? "开启" : "关闭");
        }
        else if (spec.kind === "number") {
            const input = document.createElement("input");
            input.type = "number";
            input.min = String(spec.min);
            input.max = String(spec.max);
            input.step = "1";
            input.value = String(spec.value ?? spec.min);
            control = input;
            note = `范围 ${spec.min}–${spec.max} · 默认 ${input.value}`;
        }
        else {
            const textarea = document.createElement("textarea");
            textarea.rows = 3;
            textarea.maxLength = spec.max_length || 2000;
            textarea.value = String(spec.value ?? "");
            control = textarea;
            note = `最多 ${spec.max_length || 2000} 字 · 可留空`;
        }
        control.id = "param_" + spec.name;
        control.name = "param_" + spec.name;
        // 记下这一形态的默认值：切换类型时只保留用户真正改过的输入，没动过的
        // 字段要换成新类型的默认值（否则独白会带着对辩的 80 字，脚注却写 220）。
        control.dataset.default = control instanceof HTMLInputElement && control.type === "checkbox"
            ? String(control.checked) : control.value;
        const wrap = textNode("div", "", "param-control");
        if (spec.kind === "checkbox") {
            const row = textNode("label", "", "param-switch");
            row.append(control, textNode("span", "", "switch-text"));
            wrap.append(row);
        }
        else
            wrap.append(control);
        if (spec.name in saved) {
            const prev = saved[spec.name];
            if (control instanceof HTMLInputElement && control.type === "checkbox")
                control.checked = Boolean(prev);
            else if (typeof prev === "string") {
                if (control instanceof HTMLSelectElement) {
                    // 跨形态时选项可能不同，只回填仍然存在的选项。
                    for (let i = 0; i < control.options.length; i++)
                        if (control.options[i].value === prev) {
                            control.value = prev;
                            break;
                        }
                }
                else if (control instanceof HTMLInputElement && control.type === "number"
                    && spec.min !== undefined && spec.max !== undefined) {
                    // 数字范围随形态变（对辩 30–150 字 → 独白 80–300 字）：旧值要夹进新范围，
                    // 不该让一个填过的 200 字在切到对辩后提交即被拒。
                    const n = Number(prev);
                    if (Number.isFinite(n))
                        control.value = String(Math.min(spec.max, Math.max(spec.min, n)));
                }
                else
                    control.value = prev;
            }
        }
        field.append(wrap, textNode("small", note, "param-note"));
        return field;
    }
    function paramGrid(specs, saved) {
        const grid = textNode("div", "", "param-fields");
        for (const spec of specs)
            grid.append(paramField(spec, saved));
        return grid;
    }
    async function loadParams(typeId) {
        const area = $("#param-fields");
        if (!typeId) {
            area.replaceChildren(textNode("p", "没有可用的视频类型。", "hint"));
            return;
        }
        const saved = currentParamValues();
        try {
            const result = await api("/api/params?type_id=" + encodeURIComponent(typeId));
            paramLabels = result.labels || {};
            paramKinds = {};
            for (const spec of result.params)
                paramKinds[spec.name] = spec.kind;
            const core = result.params.filter(s => !s.advanced), advanced = result.params.filter(s => s.advanced);
            const groups = result.groups || [];
            area.replaceChildren();
            for (const group of groups) {
                const inGroup = core.filter(s => s.group === group.id);
                if (!inGroup.length)
                    continue;
                const section = textNode("section", "", "param-group");
                section.append(textNode("h3", group.label, "param-group-title"), paramGrid(inGroup, saved));
                area.append(section);
            }
            if (advanced.length) {
                const details = textNode("details", "", "param-advanced");
                const summary = textNode("summary", "", "param-advanced-summary");
                summary.append(textNode("span", "进阶设置"), textNode("span", `${advanced.length} 项 · 一般用默认值即可`, "hint"));
                details.append(summary);
                const body = textNode("div", "", "param-advanced-body");
                for (const group of groups) {
                    const inGroup = advanced.filter(s => s.group === group.id);
                    if (!inGroup.length)
                        continue;
                    const section = textNode("section", "", "param-group");
                    section.append(textNode("h3", group.label, "param-group-title"), paramGrid(inGroup, saved));
                    body.append(section);
                }
                details.append(body);
                area.append(details);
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
    // ── 渠道：多运营账号 + 未就绪向导 ────────────────────────────────
    let channels = [];
    let accounts = [];
    const stateNames = { ready: "可发布", action_required: "待登录", unknown: "待核对", unchecked: "未检查", unavailable: "未就绪" };
    const accountStorageKey = "stocktalk.account";
    let unifiedAccount = localStorage.getItem(accountStorageKey) || "";
    let wizardChannel = null;
    function syncAccountFields() {
        const picker = $("#global-account");
        picker.value = unifiedAccount;
        picker.disabled = desktop;
        $("#add-account").disabled = desktop;
        $("#add-account-board").disabled = desktop;
        const form = document.querySelector(".publish-form");
        if (!form)
            return;
        formField(form, "account").value = unifiedAccount;
        const label = form.querySelector(".publish-account");
        if (label)
            label.textContent = unifiedAccount || "当前账号";
    }
    function openAccountDialog() {
        $("#account-name").value = "";
        $("#account-dialog").showModal();
        $("#account-name").focus();
    }
    function renderAccounts() {
        const area = $("#account-list");
        area.replaceChildren();
        if (!accounts.length) {
            area.append(textNode("p", "还没有运营账号，点「新增账号」创建第一个。", "hint"));
            return;
        }
        for (const account of accounts) {
            const card = textNode("div", "", "account-card");
            card.dataset.current = String(account.current);
            card.append(textNode("strong", account.name));
            card.append(textNode("span", account.current ? "当前账号" : account.default ? "默认账号" : "运营账号", "badge"));
            card.append(textNode("span", `已登录 ${account.logged_in.length}/${account.total} 个渠道（本地 cookie）`, "account-progress"));
            if (account.logged_in.length)
                card.append(textNode("small", account.logged_in.join("、"), "hint"));
            const actions = textNode("div", "", "account-actions");
            if (!account.current && !desktop) {
                const use = textNode("button", "切换到此账号", "ghost");
                use.type = "button";
                use.onclick = () => switchAccount(account.name);
                actions.append(use);
            }
            if (!account.default && !desktop) {
                const remove = textNode("button", "删除", "danger");
                remove.type = "button";
                remove.onclick = () => removeAccount(account.name);
                actions.append(remove);
            }
            if (actions.childElementCount)
                card.append(actions);
            area.append(card);
        }
        const current = accounts.find(a => a.current);
        $("#account-summary").textContent = `${accounts.length} 个账号 · 当前 ${current?.name || "—"}；每个账号需要分别登录各渠道`;
    }
    async function loadAccounts() {
        const query = unifiedAccount ? `?account=${encodeURIComponent(unifiedAccount)}` : "";
        const result = await api("/api/accounts" + query);
        accounts = result.accounts;
        renderAccounts();
    }
    async function switchAccount(name) {
        unifiedAccount = name;
        localStorage.setItem(accountStorageKey, name);
        notice(`已切换到账号 ${name}，渠道状态与发布账号都会跟着切换。`);
        await loadChannels();
    }
    async function addAccount() {
        const input = $("#account-name");
        const name = (input.value || "").trim();
        if (!name) {
            notice("请输入账号名。", "error");
            return;
        }
        try {
            const result = await api("/api/accounts", { name });
            $("#account-dialog").close();
            notice(result.created ? `账号 ${result.name} 已新增；现在为该账号逐平台登录。` : `账号 ${result.name} 已存在，已切换到该账号。`);
            await switchAccount(result.name);
        }
        catch (e) {
            notice(message(e), "error");
        }
    }
    async function removeAccount(name) {
        if (!window.confirm(`删除账号 ${name} 只会把它移出列表，不会删除 cookie 与发布记录。确认删除？`))
            return;
        try {
            const fallback = accounts.find(a => a.default)?.name || "default";
            await apiDelete(`/api/accounts/${encodeURIComponent(name)}`);
            if (unifiedAccount === name) {
                unifiedAccount = fallback;
                localStorage.setItem(accountStorageKey, fallback);
            }
            notice(`账号 ${name} 已移出列表。`);
            await loadChannels();
        }
        catch (e) {
            notice(message(e), "error");
        }
    }
    function openWizard(channel) {
        wizardChannel = channel;
        $("#wizard-title").textContent = channel.label;
        $("#wizard-state").textContent = `${stateNames[channel.state] || channel.state} · 账号 ${unifiedAccount}`;
        $("#wizard-state").dataset.state = channel.state;
        $("#wizard-summary").textContent = channel.next_action || channel.message;
        // 服务端缺 SAU 时登录按钮发不了，禁用并让摘要说明原因。
        $("#wizard-login").disabled = channel.state === "unavailable";
        const status = $("#wizard-login-status");
        status.hidden = true;
        status.textContent = "";
        $("#channel-wizard").showModal();
    }
    async function checkChannels() {
        const button = $("#check-channels");
        button.disabled = true;
        button.textContent = "检查中…";
        try {
            notice("");
            const result = await api("/api/preflight", { platforms: channels.map(c => c.id), account: unifiedAccount });
            await loadChannels();
            // 缺依赖是「查不了」，不是按钮报错：用中性提示说明下一步。
            notice(result.tool_ready ? "" : "发布工具未就绪：服务端缺少 SAU，暂时无法检查或发起登录。");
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
        const query = unifiedAccount ? `?account=${encodeURIComponent(unifiedAccount)}` : "";
        const result = await api("/api/publish/status" + query);
        channels = result.platforms;
        unifiedAccount = result.account;
        localStorage.setItem(accountStorageKey, unifiedAccount);
        const picker = $("#global-account");
        picker.replaceChildren(...result.accounts.map(name => new Option(name, name)));
        picker.onchange = () => { switchAccount(picker.value).catch(e => notice(message(e))); };
        syncAccountFields();
        loadAccounts().catch(e => notice(message(e)));
        const area = $("#channel-list");
        area.replaceChildren();
        const ready = channels.filter(c => c.state === "ready").length;
        $("#channels-summary").textContent = `已就绪 ${ready}/${channels.length} 个渠道 · 当前账号 ${unifiedAccount}；点卡片查看登录步骤`;
        const count = $("#channel-count");
        count.textContent = String(ready);
        count.hidden = false;
        if (!result.tool_ready)
            area.append(textNode("p", "发布工具未就绪：服务端缺少 SAU，网页无法发起登录与检查；由部署管理员在服务端安装后回到本页复核。", "hint"));
        for (const channel of channels) {
            const card = textNode("div", "", "channel");
            card.dataset.state = channel.state;
            card.setAttribute("role", "button");
            card.tabIndex = 0;
            card.append(textNode("strong", channel.label), textNode("span", stateNames[channel.state] || channel.state, "badge"));
            card.append(textNode("small", channel.message));
            card.onclick = () => openWizard(channel);
            card.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                openWizard(channel);
            } };
            area.append(card);
        }
        if (wizardChannel) {
            const refreshed = channels.find(c => c.id === wizardChannel?.id);
            if (refreshed) {
                wizardChannel = refreshed;
                openWizard(refreshed);
            }
        }
    }
    // 扫码登录：起后台会话 → 弹窗展示二维码 → 2s 轮询；验证码与重试都在弹窗内。
    let loginSession = null;
    let loginTimer = null;
    let loginViewVersion = -1;
    function stopLoginPolling() {
        if (loginTimer !== null) {
            window.clearInterval(loginTimer);
            loginTimer = null;
        }
    }
    async function sendLoginAction(action, okText) {
        if (!loginSession)
            return;
        try {
            await api("/api/publish/login/action", { session: loginSession, ...action });
            if (okText)
                $("#login-status").textContent = okText;
        }
        catch (e) {
            $("#login-status").textContent = message(e);
        }
    }
    async function cancelLogin() {
        // 关弹窗就释放服务端会话，否则互斥锁要空转到 5 分钟超时才还回来。
        const sid = loginSession;
        if (!sid)
            return;
        loginSession = null;
        try {
            await api("/api/publish/login/cancel", { session: sid });
        }
        catch { /* 取消是旁路 */ }
    }
    function loginFailed(text) {
        $("#login-status").textContent = text;
        $("#login-retry").hidden = false;
        $("#login-code-box").hidden = true;
        $("#login-refresh").hidden = true;
    }
    function openLoginDialog(label) {
        stopLoginPolling();
        loginSession = null;
        $("#login-title").textContent = `${label} · 扫码登录`;
        $("#login-status").textContent = "正在准备二维码…";
        $("#login-qrcode").hidden = true;
        $("#login-qrcode").removeAttribute("src");
        $("#login-page-wrap").hidden = true;
        $("#login-page").removeAttribute("src");
        $("#login-refresh").hidden = true;
        loginViewVersion = -1;
        $("#login-code-box").hidden = true;
        $("#login-code").value = "";
        $("#login-retry").hidden = true;
        $("#login-dialog").showModal();
    }
    async function pollLogin() {
        const sid = loginSession;
        if (!sid)
            return;
        const s = await api("/api/publish/login/status?session=" + encodeURIComponent(sid));
        if (loginSession !== sid)
            return; // 用户已关闭/切换会话，丢掉过期响应
        const label = channels.find(c => c.id === s.platform)?.label || s.platform || "平台";
        $("#login-title").textContent = `${label} · 扫码登录`;
        $("#login-status").textContent = s.detail || "正在等待登录…";
        if (s.qrcode) {
            $("#login-qrcode").src = s.qrcode;
            $("#login-qrcode").hidden = false;
        }
        // 活页面画面：服务端截图版本变化才换 src，页面静止时不重复拉图。
        const version = typeof s.view_version === "number" ? s.view_version : 0;
        if (s.qrcode || version > 0)
            $("#login-refresh").hidden = false;
        if (version > 0 && version !== loginViewVersion) {
            loginViewVersion = version;
            $("#login-page").src = `/api/publish/login/view?session=${encodeURIComponent(sid)}&v=${version}`;
            $("#login-page-wrap").hidden = false;
        }
        if (s.state === "awaiting_code") {
            $("#login-code-box").hidden = false;
            $("#login-code").focus();
        }
        else if (s.state === "qrcode") {
            $("#login-code-box").hidden = true;
        }
        if (s.state === "success") {
            stopLoginPolling();
            loginSession = null;
            $("#login-dialog").close();
            wizardChannel = null;
            notice(`${label} 登录成功，正在复核状态…`);
            await checkChannels();
        }
        else if (s.state === "failed" || s.state === "timeout" || s.state === "cancelled") {
            stopLoginPolling();
            loginSession = null;
            loginFailed(s.detail || (s.state === "timeout" ? "登录超时，请重试" : "登录未成功，请重试"));
        }
    }
    async function startLogin() {
        if (!wizardChannel)
            return;
        const channel = wizardChannel;
        const button = $("#wizard-login");
        const inline = $("#wizard-login-status");
        button.disabled = true;
        inline.hidden = false;
        inline.textContent = "正在发起登录…二维码会在弹窗里显示。";
        openLoginDialog(channel.label);
        try {
            const r = await api("/api/publish/login", { platform: channel.id, account: unifiedAccount });
            loginSession = r.session_id;
            await pollLogin();
            // 成功/失败时 pollLogin 已停轮询并（成功时）关闭弹窗。
            if (loginSession)
                loginTimer = window.setInterval(() => {
                    pollLogin().catch(e => { stopLoginPolling(); loginFailed(message(e)); });
                }, 2000);
        }
        catch (e) {
            stopLoginPolling();
            loginFailed(message(e));
        }
        finally {
            button.disabled = channel.state === "unavailable";
        }
    }
    $("#wizard-login").onclick = () => { startLogin().catch(e => notice(message(e))); };
    $("#login-code-submit").onclick = async () => {
        if (!loginSession)
            return;
        const code = $("#login-code").value.trim();
        if (!code) {
            $("#login-status").textContent = "请先输入验证码";
            return;
        }
        try {
            await api("/api/publish/login/code", { session: loginSession, code });
            $("#login-code").value = "";
            $("#login-code-box").hidden = true;
            $("#login-status").textContent = "验证码已提交，正在等待登录完成…";
        }
        catch (e) {
            $("#login-status").textContent = message(e);
        }
    };
    $("#login-retry").onclick = async () => {
        await cancelLogin();
        $("#login-dialog").close();
        await startLogin().catch(e => notice(message(e)));
    };
    // 刷新二维码：抖音二维码有有效期，网页不能只显示一张会过期的静态图。
    $("#login-refresh").onclick = () => {
        void sendLoginAction({ type: "refresh" }, "已请求刷新二维码，稍等页面更新…");
    };
    // 点画面 = 在服务端那个活页面上点同一位置（确认登录 / 风控 / 失效提示都能点）。
    $("#login-page").onclick = (event) => {
        const img = $("#login-page");
        const rect = img.getBoundingClientRect();
        if (!rect.width || !rect.height || !img.naturalWidth || !img.naturalHeight)
            return;
        const x = Math.round(((event.clientX - rect.left) / rect.width) * img.naturalWidth);
        const y = Math.round(((event.clientY - rect.top) / rect.height) * img.naturalHeight);
        if (x < 0 || y < 0)
            return;
        void sendLoginAction({ type: "click", x, y }, `已在页面上点击（${x}, ${y}），等待页面响应…`);
    };
    $("#login-close").onclick = () => $("#login-dialog").close();
    $("#login-dialog").addEventListener("close", () => { stopLoginPolling(); void cancelLogin(); });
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
            area.append(textNode("p", "没有符合条件的任务。点「新建视频」创建一条视频，或清空筛选条件。", "placeholder"));
        for (const task of tasks) {
            const button = document.createElement("button");
            button.className = "task-row" + (selected === task.id ? " selected" : "");
            button.dataset.status = task.status;
            const stock = textNode("span", "", "cell-stock");
            stock.append(textNode("strong", task.stock), textNode("small", `${task.type_id} · ${task.model}`));
            if (["running", "queued"].includes(task.status))
                stock.append(textNode("small", `${stageName(task.stage)} · ${task.status === "queued" ? "已排队 " + duration(secondsSince(task.created_at)) : task.started_at ? "已生成 " + duration(secondsSince(task.started_at)) : "开始时间未记录"}`, "task-progress-summary"));
            const status = textNode("span", "", "cell-status");
            status.append(textNode("span", statusNames[task.status] || task.status, "badge"));
            button.append(stock, textNode("span", stageName(task.stage), "cell-stage"), status, textNode("span", localTime(task.created_at), "cell-time"), textNode("span", "›", "cell-arrow"));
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
        if (selected !== id)
            return;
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
        progressTask = task;
        lastProgressSync = Date.now();
        renderGeneration(fragment, task);
        const script = task.result?.approved_script;
        for (const turn of script?.turns || []) {
            const p = textNode("p", "");
            p.append(textNode("b", (turn.character_name || turn.speaker) + "："), document.createTextNode(turn.line));
            d(".script").append(p);
        }
        if (!script)
            d(".script").textContent = task.status === "running" ? "正在生成脚本与媒体，请稍候…" : "暂无可审阅脚本。";
        const chosen = task.params || {};
        const summary = Object.keys(chosen).length ? Object.entries(chosen).map(([key, value]) => `${paramLabels[key] || key} ${typeof value === "boolean" ? (value ? "开" : "关") : value}`).join(" · ") : "全部使用默认值";
        for (const [key, value] of [["视频类型", task.type_id], ["对话模型", task.model], ["画幅", task.result?.canvas || "等待生成"], ["本次参数", summary], ["当前阶段", stageName(task.stage)]])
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
            syncAccountFields();
            form.onsubmit = e => { e.preventDefault(); submitPublication(id, formField(form, "platform").value); };
            d(".preflight").onclick = async () => { try {
                const r = await api("/api/preflight", { platforms: [formField(form, "platform").value], account: unifiedAccount });
                await loadChannels();
                notice(r.tool_ready ? Object.values(r.platforms).map(p => p.message).join("；") : "发布工具未就绪：请在发布主机安装外置 SAU 后复核。");
            }
            catch (e) {
                notice(message(e));
            } };
        }
        // 轮询重建详情时不要打断正在填写的发布表单或正在播放的视频。
        const body = $("#task-body");
        const prior = body.querySelector(".publish-form");
        if (prior && body.dataset.task === id && !desktop) {
            for (const name of ["platform", "schedule"])
                formField(d(".publish-form"), name).value = formField(prior, name).value;
            for (const name of ["ai", "reviewed"])
                formField(d(".publish-form"), name).checked = checked(prior, name);
            syncAccountFields();
        }
        body.dataset.task = id;
        body.dataset.status = task.status;
        body.dataset.stage = task.stage;
        body.dataset.publications = JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
        body.replaceChildren(fragment);
        if (task.status === "succeeded")
            notice("视频已生成，可以审阅成片、脚本与封面。");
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
            // 数字参数按 /api/params 下发的 kind 转，以后新增数字参数不必再来改这行。
            for (const [key, kind] of Object.entries(paramKinds))
                if (kind === "number" && key in params)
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
    for (const id of ["#add-account", "#add-account-board"])
        $(id).onclick = openAccountDialog;
    $("#cancel-account").onclick = () => $("#account-dialog").close();
    $("#close-account").onclick = () => $("#account-dialog").close();
    $("#account-form").onsubmit = (event) => { event.preventDefault(); addAccount().catch(e => notice(message(e))); };
    $("#previous").onclick = () => { offset = Math.max(0, offset - 20); list().catch(e => notice(message(e))); };
    $("#next").onclick = () => { offset += 20; list().catch(e => notice(message(e))); };
    setView("tasks");
    Promise.all([loadTypes(), loadModels(), loadChannels(), list()]).then(() => { if (location.hash.length > 1)
        return open(location.hash.slice(1)); }).catch(e => notice(message(e)));
    window.addEventListener("hashchange", () => { const id = location.hash.slice(1); if (id && id !== selected)
        open(id).catch(e => notice(message(e))); });
    let polling = false;
    setInterval(async () => {
        if (document.hidden || polling)
            return;
        polling = true;
        try {
            await list();
            const dialog = $("#task-dialog");
            if (!dialog.open || !selected)
                return;
            const id = selected;
            const t = await api("/api/tasks/" + id);
            const pubs = await api("/api/tasks/" + id + "/publications");
            if (selected !== id || !dialog.open)
                return;
            const body = $("#task-body");
            const changed = body.dataset.status !== t.status || body.dataset.publications !== JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
            const needsMedia = !body.querySelector("video") && !body.querySelector(".placeholder");
            if (changed || needsMedia)
                await open(id);
            else {
                progressTask = t;
                lastProgressSync = Date.now();
                renderGeneration(body, t);
                if (body.dataset.stage !== t.stage) {
                    body.dataset.stage = t.stage;
                    const labels = body.querySelectorAll(".metadata dt");
                    for (const label of labels)
                        if (label.textContent === "当前阶段" && label.nextElementSibling)
                            label.nextElementSibling.textContent = stageName(t.stage);
                }
            }
        }
        catch (e) {
            if (progressTask && $("#task-dialog").open)
                renderGeneration($("#task-body"), progressTask, false, message(e));
            else
                notice(message(e), "error");
        }
        finally {
            polling = false;
        }
    }, 2500);
})();
