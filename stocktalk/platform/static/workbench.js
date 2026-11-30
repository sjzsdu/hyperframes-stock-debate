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
    const statusNames = { queued: "排队中", running: "生成中", succeeded: "待审阅", failed: "失败", interrupted: "已中断", pending: "等待发布", submitting: "发布中", action_required: "需要本机操作", outcome_unknown: "结果待核对" };
    // 错误码是给程序看的；给人看要说清「发生了什么、能不能重试」。
    const errorHints = { UPSTREAM_TIMEOUT: "网关在生成过程中超时，结果可能未知，请先在平台核对再显式重试", GENERATION_FAILED: "生成中断，请检查本机媒体工具与输入数据", MODEL_UNAVAILABLE: "所选模型当前不可用，请刷新模型清单", DEPENDENCY_MISSING: "发布工具未就绪，请在服务主机完成配置", LOCAL_ACTION_REQUIRED: "需要本机登录或人工验证后再发布" };
    const humanError = (error) => {
        if (!error) return "";
        const hint = errorHints[error.code];
        return hint ? `${hint}（${error.code}）` : `${error.message || error.code || "未知错误"}`;
    };
    const localTime = (iso) => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false }); };
    function notice(message) { $("#notice").textContent = message; $("#notice").hidden = !message; }
    async function api(path, data, key) {
        const response = await fetch(path, { method: data === undefined ? "GET" : "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, ...(key ? { "Idempotency-Key": key } : {}) }, ...(data === undefined ? {} : { body: JSON.stringify(data) }) });
        const result = await response.json();
        if (!response.ok)
            throw new Error(`${result.error?.code || response.status} · ${result.error?.message || "请求失败"}`);
        return result;
    }
    const textNode = (tag, text, cls) => { const e = document.createElement(tag); e.textContent = text; if (cls)
        e.className = cls; return e; };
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
    // 参数控件由后端白名单规格生成：新增安全参数只需改服务端，页面不用硬编码。
    async function loadParams(typeId) {
        const area = $("#param-fields");
        if (!typeId) { area.replaceChildren(textNode("p", "没有可用的视频类型。", "hint")); return; }
        try {
            const result = await api("/api/params?type_id=" + encodeURIComponent(typeId));
            area.replaceChildren();
            for (const spec of result.params) {
                const label = textNode("label", "", "param-field");
                label.append(textNode("span", spec.label));
                let control;
                if (spec.kind === "select") {
                    control = document.createElement("select");
                    for (const choice of spec.choices)
                        control.append(new Option(choice.label, choice.value));
                    control.value = spec.value ?? "";
                } else if (spec.kind === "checkbox") {
                    control = document.createElement("input");
                    control.type = "checkbox";
                    control.checked = Boolean(spec.value);
                } else if (spec.kind === "number") {
                    control = document.createElement("input");
                    control.type = "number";
                    control.min = String(spec.min);
                    control.max = String(spec.max);
                    control.step = "1";
                    control.value = String(spec.value ?? spec.min);
                    label.append(textNode("small", `${spec.min}–${spec.max}`));
                } else {
                    control = document.createElement("textarea");
                    control.rows = 2;
                    control.maxLength = spec.max_length;
                    control.value = spec.value || "";
                    label.append(textNode("small", `最多 ${spec.max_length} 字`));
                }
                control.name = "param_" + spec.name;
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
    let channels = [];
    const stateNames = { ready: "可发布", action_required: "待登录", unknown: "待核对", unchecked: "未检查", unavailable: "未就绪" };
    async function loadChannels() {
        const result = await api("/api/publish/status");
        channels = result.platforms;
        const area = $("#channel-list");
        area.replaceChildren();
        if (!result.tool_ready)
            area.append(textNode("p", "发布工具未安装：请在服务主机配置外置 SAU，登录后渠道状态才会更新。", "hint"));
        for (const channel of channels) {
            const card = textNode("div", "", "channel");
            card.dataset.state = channel.state;
            card.append(textNode("strong", channel.label), textNode("span", stateNames[channel.state] || channel.state, "badge"));
            card.append(textNode("small", `${channel.message}${channel.checked_at ? " · " + localTime(channel.checked_at) : ""}`));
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
            select.value = [...select.options].some(o => o.value === chosen) ? chosen : (active?.account || "");
        }
    }
    async function checkChannels() {
        const button = $("#check-channels");
        button.disabled = true; button.textContent = "检查中…";
        try {
            notice("");
            await api("/api/preflight", { platforms: channels.map(c => c.id) });
            await loadChannels();
        } catch (e) {
            notice(message(e));
            await loadChannels();
        } finally {
            button.disabled = false; button.textContent = "检查登录状态";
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
        const result = await api("/api/tasks?" + filters);
        const area = $("#task-list");
        area.replaceChildren();
        if (!result.tasks.length)
            area.append(textNode("p", "还没有任务。选择类型与模型，生成第一条视频。", "placeholder"));
        for (const task of result.tasks) {
            const button = document.createElement("button");
            button.className = "task-row" + (selected === task.id ? " selected" : "");
            button.dataset.status = task.status;
            const top = textNode("div", "", "row-top");
            top.append(textNode("strong", task.stock), textNode("span", statusNames[task.status] || task.status, "badge"));
            button.append(top, textNode("div", `${task.type_id} · ${task.model}`), textNode("small", `${localTime(task.created_at)} · ${task.stage}`));
            button.addEventListener("click", () => open(task.id));
            area.append(button);
        }
        $("#page-number").textContent = String(offset / 20 + 1);
        $("#previous").disabled = offset === 0;
        $("#next").disabled = result.tasks.length < 20;
    }
    async function open(id) {
        selected = id;
        location.hash = id;
        const [task, pubs] = await Promise.all([api("/api/tasks/" + id), api("/api/tasks/" + id + "/publications")]);
        const fragment = $("#detail-template").content.cloneNode(true);
        function d(s) { return query(s, fragment); }
        d(".detail-title").textContent = task.result?.stock_name || task.stock;
        d(".detail-status").textContent = statusNames[task.status] || task.status;
        d(".detail-id").textContent = `任务 ${task.id}`;
        if (task.error) {
            d(".detail-error").hidden = false;
            d(".detail-error").textContent = humanError(task.error);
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
        const summary = Object.keys(chosen).length
            ? Object.entries(chosen).map(([key, value]) => `${paramNames[key] || key} ${typeof value === "boolean" ? (value ? "开" : "关") : value}`).join(" · ")
            : "全部使用默认值";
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
            d(".publish-hint").textContent = canPublish
                ? "补发只针对明确失败的平台。结果未知时请先核对远端，禁止重复提交。"
                : "成片生成成功后才能发布；这里先展示渠道与账号，方便提前准备。";
            const platformSelect = formField(form, "platform");
            const syncAccount = () => {
                const select = formField(form, "account");
                const chosen = select.value;
                select.replaceChildren(new Option("默认账号", ""));
                const active = channels.find(c => c.id === platformSelect.value);
                for (const name of active?.accounts || []) select.append(new Option(name, name));
                select.value = [...select.options].some(o => o.value === chosen) ? chosen : (active?.account || "");
            };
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
        // Do not replace an active form or a playing video during background polling.
        const old = $("#detail");
        const prior = old.querySelector(".publish-form");
        if (prior && old.dataset.task === id && !desktop) {
            for (const name of ["platform", "schedule", "account"])
                formField(d(".publish-form"), name).value = formField(prior, name).value;
            for (const name of ["ai", "reviewed"])
                formField(d(".publish-form"), name).checked = checked(prior, name);
        }
        old.dataset.task = id;
        old.dataset.status = task.status;
        old.dataset.publications = JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
        old.replaceChildren(fragment);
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
    $("#create-form").onsubmit = async (e) => { e.preventDefault(); if (busy)
        return; busy = true; $("#generate").disabled = true; try {
        const form = $("#create-form");
        if (!form.reportValidity()) return;
        const raw = Object.fromEntries(new FormData(form));
        const data = { stock: raw.stock, type_id: raw.type_id, model: raw.model };
        const params = {};
        for (const [key, value] of Object.entries(raw))
            if (key.startsWith("param_") && value !== "") params[key.slice(6)] = value;
        for (const box of form.querySelectorAll('input[type="checkbox"][name^="param_"]'))
            params[box.name.slice(6)] = box.checked;
        for (const key of ["duration_minutes", "max_line_chars", "news_limit"])
            if (key in params) params[key] = Number(params[key]);
        data.params = params;
        const fingerprint = JSON.stringify(data);
        if (!pendingKey || pendingKey.fingerprint !== fingerprint)
            pendingKey = { fingerprint, key: crypto.randomUUID() };
        const task = await api("/api/tasks", data, pendingKey.key);
        notice("任务已入队，生成完成后可审阅成片。");
        await list();
        await open(task.id);
        pendingKey = null;
    }
    catch (e) {
        notice(message(e));
    }
    finally {
        busy = false;
        $("#generate").disabled = false;
    } };
    $("#refresh-models").onclick = loadModels;
    $("#filter-form").onsubmit = e => { e.preventDefault(); offset = 0; list().catch(e => notice(message(e))); };
    $("#refresh").onclick = () => Promise.all([list(), loadChannels(), selected ? open(selected) : Promise.resolve()]).catch(e => notice(message(e)));
    $("#check-channels").onclick = () => checkChannels().catch(e => notice(message(e)));
    $("#previous").onclick = () => { offset = Math.max(0, offset - 20); list().catch(e => notice(message(e))); };
    $("#next").onclick = () => { offset += 20; list().catch(e => notice(message(e))); };
    Promise.all([loadTypes(), loadModels(), loadChannels(), list()]).then(() => { if (location.hash.length > 1)
        return open(location.hash.slice(1)); }).catch(e => notice(message(e)));
    window.addEventListener("hashchange", () => { const id = location.hash.slice(1); if (id && id !== selected)
        open(id).catch(e => notice(message(e))); });
    setInterval(async () => {
        if (document.hidden)
            return;
        try {
            await list();
            if (selected) {
                const t = await api("/api/tasks/" + selected);
                const pubs = await api("/api/tasks/" + selected + "/publications");
                const changed = $("#detail").dataset.status !== t.status || $("#detail").dataset.publications !== JSON.stringify(pubs.publications.map(p => [p.id, p.status]));
                const needsMedia = !$("#detail").querySelector("video") && !$("#detail").querySelector(".placeholder");
                if (changed || needsMedia)
                    await open(selected);
                $("#detail").dataset.status = t.status;
            }
        }
        catch (e) {
            notice(message(e));
        }
    }, 2500);
})();
