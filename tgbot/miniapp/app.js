(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const telegram = window.Telegram?.WebApp;
  const views = ["gate", "home", "new", "active", "archive", "meeting-report", "detail", "office", "account"];
  const calendarDay = new Intl.DateTimeFormat("ru-RU", { dateStyle: "long", timeZone: "UTC" });
  const signed = { Authorization: "tma " + (telegram?.initData || "") };
  let session, view = "gate", detailId, detailState, returnTo, currentStop;
  let uploadKey, linkKey, archiveTimer, archiveSequence = 0, activeBusy = false;
  let archiveItems = [], nextPage = null;
  let meetingReport, reportLoading = false;
  let protocolState, protocolRequest;
  let protocolVersion, protocolEdit, recordSequence = 0;
  let officeBusy = false, draftSubmission;
  let originalDownload;

  function idempotencyKey() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  }

  function node(tag, content, className) {
    const item = document.createElement(tag);
    if (content) item.textContent = content;
    if (className) item.className = className;
    return item;
  }

  async function api(path, method = "GET", data, file = false) {
    const headers = { ...signed };
    if (data) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch("./api/" + path, { method, headers, body: data ? JSON.stringify(data) : undefined });
    } catch {
      throw new Error("Связь с сервером прервалась. Попробуйте ещё раз.");
    }
    const filename = response.headers.get("X-Cabinet-Filename");
    if (file && response.ok && filename) return { blob: await response.blob(), filename: decodeURIComponent(filename) };
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(result.error || "Сервис временно недоступен. Попробуйте ещё раз.");
    }
    return result;
  }

  function chatLink(anchor, url) {
    anchor.href = url;
    anchor.onclick = (event) => {
      if (telegram?.openTelegramLink) {
        event.preventDefault();
        telegram.openTelegramLink(url);
      }
    };
    anchor.hidden = false;
  }

  function dateLabel(date) {
    return calendarDay.format(new Date(date + "T00:00:00Z"));
  }

  function line(item, includeDay = false) {
    const date = [item.date_label, includeDay ? dateLabel(item.date) : "", item.time].filter(Boolean).join(" ");
    const minutes = item.duration ? Math.max(1, Math.round(item.duration / 60)) + " мин" : "";
    return [date, minutes, item.status, item.partial ? "Неполная запись" : ""].filter(Boolean).join(" · ");
  }

  function recordButton(item, includeDay = false) {
    const button = node("button", "", "record-row");
    button.type = "button";
    button.append(node("strong", item.title), node("span", line(item, includeDay), "meta"));
    button.addEventListener("click", () => openRecord(item.id, view));
    return button;
  }

  async function recent() {
    const list = $("recent");
    if (!list.hasChildNodes()) list.textContent = "Загружаю встречи…";
    try {
      const { items } = await api("archive");
      list.replaceChildren(...items.slice(0, 4).map(item => recordButton(item, true)));
      if (!items.length) list.textContent = "Здесь появятся ваши первые встречи.";
    } catch (error) {
      list.textContent = error.message;
    }
  }

  function show(name, focus = true) {
    view = name;
    for (const id of views) $(id).hidden = id !== name;
    $("tabs").hidden = name === "gate" || name === "account";
    for (const button of $("tabs").querySelectorAll("button")) {
      if (button.dataset.view === name) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    if (name === "home") recent();
    if (name === "active") refreshActive();
    if (name === "archive") loadArchive(false);
    if (name === "meeting-report") loadMeetingReport();
    if (focus) {
      const heading = $(name).querySelector("h1");
      heading.tabIndex = -1;
      heading.focus();
      window.scrollTo(0, 0);
    }
  }

  async function openRecord(id, source = "home") {
    detailId = id;
    detailState = null;
    protocolState = null;
    protocolVersion = null;
    endProtocolEdit();
    returnTo = ["home", "archive", "active"].includes(source) ? source : "archive";
    $("detail-title").textContent = "Расшифровка";
    $("record-info").textContent = "";
    $("record-status").textContent = "Загружаю встречу…";
    $("transcript-status").textContent = "";
    $("protocol-status").textContent = "";
    $("protocol-generation-status").textContent = "";
    $("prepare-protocol").hidden = true;
    for (const name of ["record-partial", "reading", "protocol-panel", "original-files", "record-chat"]) $(name).hidden = true;
    $("protocol-panel").open = false;
    $("original-files").open = false;
    $("original-files-status").textContent = "";
    show("detail");
    await refreshRecord();
  }

  async function refreshRecord() {
    const id = detailId;
    const sequence = ++recordSequence;
    try {
      const item = await api("record/" + encodeURIComponent(id));
      if (view !== "detail" || detailId !== id || sequence !== recordSequence) return;
      detailState = item.state;
      $("detail-title").textContent = item.title;
      $("record-info").textContent = line(item, true);
      $("record-status").textContent = item.text ? "" : item.state === "active"
        ? "Текст появится здесь после обработки записи."
        : "Откройте встречу в чате, чтобы посмотреть доступные действия.";
      $("record-partial").hidden = !item.partial;
      $("transcript").textContent = item.text;
      $("download-transcript").dataset.filename = resultFilename(item);
      $("reading").hidden = !item.text;
      $("original-files").hidden = !item.original_text && !item.original_recording;
      $("download-original-text").hidden = !item.original_text;
      $("download-original-recording").hidden = !item.original_recording;
      $("protocol").textContent = item.protocol;
      protocolVersion = item.protocol_version;
      $("edit-protocol").hidden = !protocolVersion;
      $("download-protocol").dataset.filename = resultFilename(item, "протокол");
      $("protocol-panel").hidden = !item.protocol && !protocolEdit;
      if (item.protocol && ["queued", "running", "done"].includes(protocolState)) $("protocol-panel").open = true;
      showProtocolState(item.protocol_state);
      chatLink($("record-chat"), item.chat_url);
    } catch (error) {
      if (view === "detail" && detailId === id && sequence === recordSequence) $("record-status").textContent = error.message;
    }
  }

  function startProtocolEdit() {
    if (!protocolVersion) return;
    protocolEdit = { id: detailId, version: protocolVersion };
    $("protocol-input").value = $("protocol").textContent;
    $("protocol-actions").hidden = $("protocol").hidden = true;
    $("protocol-edit").hidden = false;
    $("protocol-status").textContent = "";
    $("protocol-input").focus();
  }

  function endProtocolEdit() {
    protocolEdit = null;
    $("protocol-input").value = "";
    $("protocol-input").readOnly = false;
    $("save-protocol").disabled = $("cancel-protocol").disabled = false;
    $("protocol-edit").hidden = true;
    $("protocol-actions").hidden = $("protocol").hidden = false;
    $("protocol-panel").hidden = !$("protocol").textContent;
  }

  async function saveProtocolEdit(event) {
    event.preventDefault();
    const edit = protocolEdit;
    if (!edit || $("save-protocol").disabled) return;
    const text = $("protocol-input").value;
    $("protocol-input").readOnly = true;
    $("save-protocol").disabled = $("cancel-protocol").disabled = true;
    $("protocol-status").textContent = "Сохраняю…";
    try {
      const result = await api("record/" + encodeURIComponent(edit.id) + "/protocol", "PUT", { version: edit.version, text });
      if (protocolEdit !== edit) return;
      ++recordSequence;
      $("protocol").textContent = result.text;
      protocolVersion = result.version;
      $("edit-protocol").hidden = false;
      endProtocolEdit();
      $("protocol-status").textContent = result.cloud_saved
        ? "Изменения сохранены и загружены в Nextcloud."
        : "Изменения сохранены. Выгрузка в Nextcloud повторится автоматически.";
      $("download-protocol").focus();
    } catch (error) {
      if (protocolEdit === edit) {
        $("protocol-status").textContent = error.message;
        $("protocol-input").readOnly = false;
        $("save-protocol").disabled = $("cancel-protocol").disabled = false;
      }
    }
  }

  function showProtocolState(state) {
    protocolState = state;
    const button = $("prepare-protocol");
    button.hidden = !["available", "failed"].includes(state);
    button.disabled = protocolRequest === detailId;
    button.textContent = state === "failed" ? "Повторить подготовку протокола" : "Подготовить протокол";
    $("protocol-generation-status").textContent = ({
      queued: "Протокол в очереди. К этой встрече можно вернуться позже.",
      running: "Готовлю протокол локально…",
      failed: "Подготовить протокол не удалось. Можно повторить попытку.",
      "too-long": "Для локального протокола нужен текст до 100 000 символов.",
    })[state] || "";
  }

  async function prepareProtocol() {
    const id = detailId;
    if (protocolRequest === id) return;
    protocolRequest = id;
    $("prepare-protocol").disabled = true;
    try {
      const result = await api("record/" + encodeURIComponent(id) + "/protocol", "POST");
      if (view === "detail" && detailId === id) {
        showProtocolState(result.state);
        await refreshRecord();
      }
    } catch (error) {
      if (view === "detail" && detailId === id) $("protocol-generation-status").textContent = error.message;
    } finally {
      if (protocolRequest === id) protocolRequest = null;
      if (detailId === id) $("prepare-protocol").disabled = false;
    }
  }

  function resultFilename(item, label = "") {
    const title = Array.from(item.title.replace(/[<>:"/\\|?*\u0000-\u001f]/g, " ").trim())
      .slice(0, 70).join("") || "Расшифровка";
    const stamp = [item.date, item.time.replace(":", "-")].join(" ");
    return [stamp, title, label, item.partial ? "неполная запись" : ""].filter(Boolean).join(" — ") + ".txt";
  }

  async function copyResult(name) {
    const id = detailId;
    const result = $(name);
    const status = $(name + "-status");
    const text = result.textContent;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      if (view === "detail" && detailId === id) status.textContent = "Текст скопирован.";
    } catch {
      if (view !== "detail" || detailId !== id) return;
      const selection = window.getSelection();
      if (!selection) {
        status.textContent = "Выделите текст, чтобы скопировать его вручную.";
        return;
      }
      const range = document.createRange();
      range.selectNodeContents(result);
      selection.removeAllRanges();
      selection.addRange(range);
      status.textContent = "Текст выделен. Скопируйте его через меню устройства.";
    }
  }

  function downloadText(text, filename, type = "text/plain;charset=utf-8") {
    if (!text) return;
    downloadFile(new Blob([text], { type }), filename);
  }

  function downloadFile(file, filename) {
    const url = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function downloadOriginal(kind) {
    if (originalDownload) return;
    const id = detailId;
    originalDownload = id;
    const status = $("original-files-status");
    status.textContent = "Готовлю файл…";
    try {
      const result = await api("record/" + encodeURIComponent(id) + "/files/" + kind, "GET", null, true);
      if (view === "detail" && detailId === id) {
        downloadFile(result.blob, result.filename);
        status.textContent = "";
      }
    } catch (error) {
      if (view === "detail" && detailId === id) status.textContent = error.message;
    } finally {
      originalDownload = null;
    }
  }

  function selectOfficeTool() {
    const tool = $("office-tool").value;
    const draft = ["task", "event"].includes(tool);
    draftSubmission = null;
    $("office-draft-text").value = "";
    $("office-draft").hidden = !draft;
    $("office-draft-hint").textContent = tool === "event"
      ? "Например: Встреча по поставкам; начало: завтра в 14:00; длительность: 45 минут."
      : "Например: Обновить график поставок к пятнице.";
    $("office-dates").hidden = !["agenda", "history", "report", "employee"].includes(tool);
    $("office-free").hidden = tool !== "free";
    $("office-question").hidden = tool !== "wiki";
    $("office-zoom").hidden = tool !== "zoom";
    $("office-submit").textContent = draft ? "Подготовить черновик" : tool === "wiki" ? "Найти ответ" : "Открыть";
    $("office-result").replaceChildren();
    $("office-status").textContent = "";
  }

  function officeArguments(tool) {
    if (["task", "event"].includes(tool)) {
      const text = $("office-draft-text").value.trim();
      if (!text) throw new Error("Введите текст черновика.");
      return text;
    }
    if (tool === "wiki") return $("office-ask").value.trim();
    if (tool === "zoom") {
      const url = $("office-zoom-link").value.trim();
      const project = $("office-zoom-project").value.trim();
      if (project && !url) throw new Error("Укажите ссылку на встречу Zoom.");
      return [url, project].filter(Boolean).join(" ");
    }
    if (tool === "free") return $("office-minutes").value + " " + $("office-days").value;
    if (!$("office-dates").hidden) {
      const first = $("office-from").value;
      const last = $("office-to").value;
      if (first && last) return first + " " + last;
      if (first || last) throw new Error("Укажите начало и конец периода.");
    }
    return "";
  }

  async function runOffice(data, file = false, area = "office") {
    if (officeBusy) return;
    officeBusy = true;
    const status = $(area + "-status");
    if (area === "office") $("office-tool").disabled = $("office-submit").disabled = true;
    status.textContent = file ? "Готовлю файл…" : "Загружаю…";
    try {
      const result = await api(area, "POST", data, file);
      if (view !== area) return;
      if (result.blob) {
        downloadFile(result.blob, result.filename);
        status.textContent = "";
        return;
      }
      const output = $(area + "-result");
      output.replaceChildren();
      for (const item of result.messages || []) {
        const card = node("div", "", "office-result");
        if (item.text) card.append(node("p", item.text, "transcript"));
        for (const row of item.buttons) {
          const group = node("div", "", "transcript-actions");
          for (const option of row) {
            const control = node(option.url ? "a" : "button", option.label);
            if (option.url) {
              control.className = "secondary action";
              control.href = option.url;
              control.target = "_blank";
              control.rel = "noopener noreferrer";
            } else {
              control.type = "button";
              control.addEventListener("click", () => runOffice({ key: option.key }, option.file, area));
            }
            group.append(control);
          }
          card.append(group);
        }
        output.append(card);
      }
      if (result.input_key) {
        const form = node("form");
        const input = node("textarea");
        const label = node("label", "Новое значение");
        input.id = "office-new-value";
        input.required = true;
        input.maxLength = result.input_limit || 12000;
        input.rows = 4;
        label.htmlFor = input.id;
        const submit = node("button", "Проверить значение", "primary");
        submit.type = "submit";
        form.append(label, input, submit);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          if (input.value.trim()) runOffice({ key: result.input_key, text: input.value }, false, area);
        });
        output.append(form);
        input.focus();
      }
      status.textContent = output.children.length ? "" : "Действие завершено.";
      if (area === "account") $("account-refresh").hidden = false;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      if (view !== area) status.textContent = "";
      $("office-tool").disabled = $("office-submit").disabled = false;
      officeBusy = false;
    }
  }

  function resetMeetingReport() {
    meetingReport = null;
    $("meeting-report-summary").hidden = $("download-report").hidden = true;
    $("meeting-report-status").textContent = "";
  }

  async function loadMeetingReport() {
    if (reportLoading) return;
    resetMeetingReport();
    const first = $("report-from");
    const last = $("report-to");
    const submit = $("meeting-report-form").querySelector('button[type="submit"]');
    const query = new URLSearchParams();
    if (first.value) query.set("from", first.value);
    if (last.value) query.set("to", last.value);
    reportLoading = first.disabled = last.disabled = submit.disabled = true;
    $("meeting-report-status").textContent = "Собираю отчёт…";
    try {
      const report = await api("meeting-report?" + query);
      meetingReport = report;
      first.value = report.from;
      last.value = report.to;
      const items = report.items;
      $("report-total").textContent = items.length;
      $("report-protocols").textContent = items.filter(item => item.has_protocol).length;
      for (const state of ["ready", "active", "attention"]) {
        $("report-" + state).textContent = items.filter(item => item.state === state).length;
      }
      $("meeting-report-summary").hidden = false;
      $("download-report").hidden = !items.length;
      $("meeting-report-status").textContent = items.length ? "" : "За этот период встреч нет.";
    } catch (error) {
      $("meeting-report-status").textContent = error.message;
    } finally {
      reportLoading = first.disabled = last.disabled = submit.disabled = false;
    }
  }

  function downloadMeetingReport() {
    if (!meetingReport) return;
    function cell(value) {
      const text = String(value);
      const literal = /^[\s\uFEFF]*[=+\-@＝＋－＠]|^[\t\r\n]/u.test(text) ? "'" + text : text;
      return '"' + literal.replaceAll('"', '""') + '"';
    }
    const rows = [["Дата", "Время", "Что означает время", "Встреча", "Статус", "Протокол", "Неполная запись"]];
    for (const item of meetingReport.items) {
      rows.push([item.date, item.time, item.date_label, item.title, item.status,
                 item.has_protocol ? "Готов" : "—", item.partial ? "Да" : "—"]);
    }
    const csv = rows.map(row => row.map(cell).join(";")).join("\r\n");
    downloadText("\uFEFF" + csv, "Отчёт по встречам — " + meetingReport.from + " — " + meetingReport.to + ".csv",
                 "text/csv;charset=utf-8");
  }

  function showArchive() {
    const list = $("history");
    list.replaceChildren();
    let date;
    for (const item of archiveItems) {
      if (date !== item.date) list.append(node("h2", dateLabel(item.date), "day"));
      list.append(recordButton(item));
      date = item.date;
    }
    $("more").hidden = !nextPage;
    $("archive-status").textContent = archiveItems.length ? "" : "Расшифровки не найдены.";
  }

  async function loadArchive(append) {
    const seq = ++archiveSequence;
    const query = new URLSearchParams();
    for (const [key, id] of [["q", "search"], ["from", "since"], ["to", "until"]]) {
      const value = $(id).value.trim();
      if (value) query.set(key, value);
    }
    if (append && nextPage) query.set("cursor", nextPage);
    if (!append) {
      $("history").replaceChildren();
      $("more").hidden = true;
      $("archive-status").textContent = "Загружаю расшифровки…";
    }
    $("more").disabled = true;
    try {
      const result = await api("archive?" + query);
      if (seq !== archiveSequence) return;
      archiveItems = append ? archiveItems.concat(result.items) : result.items;
      nextPage = result.next;
      showArchive();
    } catch (error) {
      if (seq === archiveSequence) $("archive-status").textContent = error.message;
    } finally {
      if (seq === archiveSequence) $("more").disabled = false;
    }
  }

  function captureRow(item) {
    const row = node("article", "", "capture");
    row.append(node("strong", item.title), node("p", item.time + " · " + item.status, "meta"));
    if (item.can_stop) {
      const stop = node("button", "Остановить запись");
      stop.type = "button";
      stop.addEventListener("click", () => {
        currentStop = item.id;
        refreshActive();
      });
      if (currentStop === item.id) {
        const confirm = node("fieldset");
        confirm.append(node("legend", "Завершить эту запись?"));
        const actions = node("div", "", "actions");
        const yes = node("button", "Завершить", "primary");
        const no = node("button", "Продолжить запись");
        yes.type = no.type = "button";
        yes.addEventListener("click", async () => {
          yes.disabled = no.disabled = true;
          try {
            await api("stop/" + item.id, "POST");
            currentStop = null;
            await refreshActive();
          } catch (error) {
            $("active-status").textContent = error.message;
            yes.disabled = no.disabled = false;
          }
        });
        no.addEventListener("click", () => { currentStop = null; refreshActive(); });
        actions.append(yes, no);
        confirm.append(actions);
        row.append(confirm);
      } else {
        row.append(stop);
      }
    }
    return row;
  }

  async function refreshActive() {
    if (activeBusy) return;
    activeBusy = true;
    if (!$("captures").hasChildNodes() && !$("processing").hasChildNodes()) {
      $("active-status").textContent = "Проверяю записи…";
    }
    try {
      const result = await api("active");
      $("captures").replaceChildren(...result.items.map(captureRow));
      $("processing").replaceChildren(...result.processing.map(item => recordButton(item, true)));
      if (result.processing.length) $("processing").prepend(node("h2", "Обрабатываются"));
      const empty = !result.items.length && !result.processing.length;
      $("active-status").textContent = empty ? "Сейчас активных записей нет." : "";
      $("active-new").hidden = !empty;
    } catch (error) {
      $("active-status").textContent = error.message;
    } finally {
      activeBusy = false;
    }
  }

  function showMethod(method) {
    $("upload-form").hidden = method !== "file";
    $("link-form").hidden = method !== "link";
    $("pick-file").setAttribute("aria-pressed", method === "file");
    $("pick-link").setAttribute("aria-pressed", method === "link");
    $("new-status").textContent = "";
  }

  function upload(file, key, kind, onProgress) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", "./api/upload");
      request.responseType = "json";
      request.timeout = 1860000;
      request.setRequestHeader("Authorization", signed.Authorization);
      request.setRequestHeader("Idempotency-Key", key);
      request.setRequestHeader("X-Recording-Name", encodeURIComponent(file.name));
      request.setRequestHeader("X-Recording-Kind", kind);
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.upload.onprogress = event => {
        if (event.lengthComputable) onProgress(Math.round(event.loaded / event.total * 100));
      };
      request.onload = () => {
        if (request.status >= 200 && request.status < 300 && request.response?.material) resolve(request.response);
        else reject(new Error(request.response?.error || "Не удалось загрузить файл. Попробуйте ещё раз."));
      };
      request.onerror = request.ontimeout = () => reject(new Error("Загрузка прервалась. Попробуйте ещё раз."));
      request.send(file);
    });
  }

  $("upload-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const file = $("recording").files[0];
    const suffix = file?.name.match(/\.[^.]+$/)?.[0].toLowerCase();
    if (!file || !session.extensions.includes(suffix)) {
      $("new-status").textContent = "Выберите аудио- или видеофайл поддерживаемого формата.";
      return;
    }
    if (!file.size || file.size > session.max_bytes) {
      $("new-status").textContent = "Выберите непустой файл допустимого размера.";
      return;
    }
    const submit = event.currentTarget.querySelector('button[type="submit"]');
    const progress = $("upload-progress");
    submit.disabled = $("recording").disabled = $("recording-kind").disabled = $("pick-link").disabled = true;
    $("new-status").textContent = "Загружаю файл…";
    progress.hidden = false;
    progress.value = 0;
    try {
      uploadKey ||= idempotencyKey();
      const kind = $("recording-kind").value;
      const result = await upload(file, uploadKey, kind, value => { progress.value = value; });
      $("upload-form").reset();
      uploadKey = null;
      $("new-status").textContent = kind === "meeting" ? "Файл принят. Расшифровка появится в архиве."
        : "Файл принят. Готовый черновик появится в «Рабочие инструменты» → «Черновики».";
      if (view === "new" && kind === "meeting") await openRecord(result.material, "active");
    } catch (error) {
      $("new-status").textContent = error.message;
    } finally {
      progress.hidden = true;
      submit.disabled = $("recording").disabled = $("recording-kind").disabled = false;
      $("pick-link").disabled = !session.telemost;
    }
  });

  $("link-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = event.currentTarget.querySelector('button[type="submit"]');
    submit.disabled = $("invite").disabled = $("pick-file").disabled = true;
    $("new-status").textContent = "Запускаю запись…";
    try {
      linkKey ||= idempotencyKey();
      await api("start", "POST", { url: $("invite").value.trim(), key: linkKey });
      $("link-form").reset();
      linkKey = null;
      $("new-status").textContent = "Запись запрошена.";
      if (view === "new") show("active");
    } catch (error) {
      $("new-status").textContent = error.message;
    } finally {
      submit.disabled = $("invite").disabled = $("pick-file").disabled = false;
    }
  });

  async function initialize() {
    show("gate", false);
    $("gate-message").textContent = "Проверяю доступ…";
    $("try-again").hidden = true;
    $("connect").hidden = $("connect-here").hidden = true;
    if (!telegram?.initData) {
      $("gate-message").textContent = "Откройте «Кабинет» из личного чата с ботом в Telegram.";
      return;
    }
    telegram.ready();
    telegram.expand();
    try {
      session = await api("session");
      chatLink($("chat-link"), session.chat_url);
      if (!session.linked) {
        $("gate-message").textContent = "Подключите личный Nextcloud, чтобы открыть рабочие материалы.";
        if (session.office) $("connect-here").hidden = false;
        else chatLink($("connect"), session.chat_url + "?start=cabinet-account");
        $("try-again").hidden = false;
        return;
      }
      $("connect").hidden = true;
      $("office-entry").hidden = !session.office;
      $("account-entry").hidden = !session.office;
      $("office-zoom-option").hidden = !session.zoom;
      $("office-telemost-option").hidden = !session.telemost;
      $("methods").hidden = !session.telemost;
      if (!session.telemost) $("home-hint").textContent = "Загрузите аудио или видео, чтобы получить расшифровку.";
      $("recording").accept = session.extensions.join(",");
      $("upload-limit").textContent = "До " + Math.floor(session.max_bytes / (1024 * 1024)) + " МБ.";
      $("time-zone").textContent = "Время в списке — " + (session.time_zone === "Europe/Moscow" ? "московское" : session.time_zone) + ".";
      const id = new URLSearchParams(location.search).get("material");
      if (id && /^[A-Za-z0-9_-]{12}$/.test(id)) await openRecord(id, "archive");
      else show("home");
    } catch (error) {
      $("gate-message").textContent = error.message;
      $("try-again").hidden = false;
    }
  }

  for (const button of document.querySelectorAll("button[data-view]")) {
    button.addEventListener("click", () => show(button.dataset.view));
  }
  $("back").addEventListener("click", () => show(returnTo));
  $("prepare-protocol").addEventListener("click", prepareProtocol);
  for (const id of ["connect-here", "account-entry"]) {
    $(id).addEventListener("click", () => {
      if (officeBusy) return;
      $("account-result").replaceChildren();
      $("account-refresh").hidden = true;
      show("account");
      runOffice({ tool: "account", args: "" }, false, "account");
    });
  }
  for (const id of ["account-back", "account-refresh"]) $(id).addEventListener("click", initialize);
  for (const kind of ["text", "recording"]) {
    $("download-original-" + kind).addEventListener("click", () => downloadOriginal(kind));
  }
  $("office-tool").addEventListener("change", selectOfficeTool);
  $("office-draft-text").addEventListener("input", () => { draftSubmission = null; });
  $("office-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const tool = $("office-tool").value;
    try {
      const request = { tool, args: officeArguments(tool) };
      if (["task", "event"].includes(tool)) {
        draftSubmission ||= idempotencyKey();
        request.submission = draftSubmission;
      }
      runOffice(request);
    } catch (error) {
      $("office-status").textContent = error.message;
    }
  });
  $("edit-protocol").addEventListener("click", startProtocolEdit);
  $("protocol-edit").addEventListener("submit", saveProtocolEdit);
  $("cancel-protocol").addEventListener("click", async () => {
    endProtocolEdit();
    $("protocol-status").textContent = "";
    await refreshRecord();
    $("edit-protocol").focus();
  });
  for (const name of ["transcript", "protocol"]) {
    $("copy-" + name).addEventListener("click", () => copyResult(name));
    $("download-" + name).addEventListener("click", () =>
      downloadText($(name).textContent, $("download-" + name).dataset.filename));
  }
  $("meeting-report-form").addEventListener("submit", (event) => { event.preventDefault(); loadMeetingReport(); });
  for (const id of ["report-from", "report-to"]) $(id).addEventListener("input", resetMeetingReport);
  $("download-report").addEventListener("click", downloadMeetingReport);
  $("try-again").addEventListener("click", initialize);
  $("pick-file").addEventListener("click", () => showMethod("file"));
  $("pick-link").addEventListener("click", () => showMethod("link"));
  $("recording").addEventListener("change", () => { uploadKey = null; });
  $("recording-kind").addEventListener("change", () => { uploadKey = null; });
  $("invite").addEventListener("input", () => { linkKey = null; });
  $("search").addEventListener("input", () => {
    clearTimeout(archiveTimer);
    archiveTimer = setTimeout(() => loadArchive(false), 250);
  });
  for (const id of ["since", "until"]) $(id).addEventListener("change", () => loadArchive(false));
  $("more").addEventListener("click", () => loadArchive(true));
  telegram?.onEvent?.("activated", () => {
    if (view === "detail") refreshRecord();
  });
  window.setInterval(() => {
    if (document.hidden) return;
    if (view === "active" && !currentStop) refreshActive();
    if (view === "detail" && (detailState === "active" || ["queued", "running"].includes(protocolState))) refreshRecord();
  }, 8000);
  initialize();
})();
