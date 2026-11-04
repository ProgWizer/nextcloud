"use strict";

const start = document.getElementById("start");
const stop = document.getElementById("stop");
const notice = document.getElementById("notice");

function setEnabled(enabled) {
  start.disabled = !enabled;
  stop.disabled = !enabled;
}

async function send(command, text) {
  setEnabled(false);
  try {
    await window.zoomSdk[command]();
    notice.textContent = text;
  } catch {
    notice.textContent = "Zoom отклонил запрос. Проверьте разрешение организатора и настройки приложения.";
  } finally {
    setEnabled(true);
  }
}

start.addEventListener("click", () => send("startRTMS", "Запрос отправлен. Проверьте статус записи в Telegram."));
stop.addEventListener("click", () => send("stopRTMS", "Запрошено завершение. Результат появится в Telegram."));

async function configure() {
  try {
    const response = await window.zoomSdk.config({
      version: "0.16",
      capabilities: ["startRTMS", "stopRTMS"],
    });
    if (response.runningContext === "inMeeting") {
      setEnabled(true);
      notice.textContent = "Подтвердите запрос в Telegram и запустите передачу звука.";
    }
  } catch {
    notice.textContent = "Откройте установленное приложение в настольном клиенте Zoom.";
  }
}

void configure();
