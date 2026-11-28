(() => {
  const params = new URLSearchParams(window.location.search);
  const lang = params.get("lang") === "ru" ? "ru" : "en";
  const tokenParam = params.get("token") || "";
  const token = /^[A-Za-z0-9_-]{24}$/.test(tokenParam) ? tokenParam : null;
  const telegram = window.Telegram && window.Telegram.WebApp;
  const copy = {
    en: {
      title: "Device time zone",
      clockLabel: "Current local time",
      button: "Use this time zone",
      preview: "Preview mode — this choice has not been saved.",
      unavailable: "Telegram is unavailable in this preview. Nothing was saved.",
      missingToken: "This preview has no valid session token. Nothing was saved.",
      failed: "Could not send the time zone. Please try again.",
      sending: "Sending to Telegram…",
      unknown: "Your local time zone is unavailable.",
      utc: "UTC",
      cities: {
        "Asia/Almaty": "Almaty",
        "Asia/Qyzylorda": "Qyzylorda",
        "Asia/Astana": "Astana",
        "Europe/Moscow": "Moscow",
        "Europe/London": "London",
        "America/New_York": "New York",
        "America/Los_Angeles": "Los Angeles",
        "Asia/Tokyo": "Tokyo",
        "Asia/Dubai": "Dubai",
        "Europe/Paris": "Paris",
        "Europe/Berlin": "Berlin",
        "Asia/Singapore": "Singapore"
      }
    },
    ru: {
      title: "Часовой пояс устройства",
      clockLabel: "Текущее местное время",
      button: "Использовать этот пояс",
      preview: "Режим предпросмотра — выбор не сохранён.",
      unavailable: "Telegram недоступен в предпросмотре. Ничего не сохранено.",
      missingToken: "В предпросмотре нет действительного токена. Ничего не сохранено.",
      failed: "Не удалось отправить часовой пояс. Попробуйте ещё раз.",
      sending: "Отправляем в Telegram…",
      unknown: "Не удалось определить часовой пояс устройства.",
      utc: "Всемирное координированное время",
      cities: {
        "Asia/Almaty": "Алматы",
        "Asia/Qyzylorda": "Кызылорда",
        "Asia/Astana": "Астана",
        "Europe/Moscow": "Москва",
        "Europe/London": "Лондон",
        "America/New_York": "Нью-Йорк",
        "America/Los_Angeles": "Лос-Анджелес",
        "Asia/Tokyo": "Токио",
        "Asia/Dubai": "Дубай",
        "Europe/Paris": "Париж",
        "Europe/Berlin": "Берлин",
        "Asia/Singapore": "Сингапур"
      }
    }
  }[lang];

  document.documentElement.lang = lang;
  document.title = lang === "ru" ? "Часовой пояс устройства" : "Device time zone";
  document.getElementById("zone-label").textContent = copy.title;
  document.getElementById("clock").setAttribute("aria-label", copy.clockLabel);
  const confirm = document.getElementById("confirm");
  confirm.textContent = copy.button;

  if (telegram) {
    document.body.classList.add("telegram");
    try { telegram.ready(); } catch (_) { /* Keep the screen usable if the bridge is partial. */ }
  }

  let zone = null;
  try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || null; } catch (_) { /* Use the explicit unavailable state below. */ }
  if (["GMT", "Etc/UTC", "Etc/GMT"].includes(zone)) zone = "UTC";

  const isUtc = zone === "UTC";
  const city = document.getElementById("city");
  const iana = document.getElementById("iana-zone");
  const time = document.getElementById("local-time");
  const offset = document.getElementById("utc-offset");
  const status = document.getElementById("status");

  if (zone) {
    city.textContent = isUtc ? "UTC" : (copy.cities[zone] || zone.split("/").pop().replaceAll("_", " "));
    iana.textContent = isUtc ? copy.utc : zone;
    const formatter = new Intl.DateTimeFormat(lang === "ru" ? "ru-RU" : "en-GB", {
      timeZone: zone,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23"
    });
    const updateClock = () => {
      const now = new Date();
      time.dateTime = now.toISOString();
      time.textContent = formatter.format(now);
      const minutes = -now.getTimezoneOffset();
      const sign = minutes < 0 ? "−" : "+";
      const absolute = Math.abs(minutes);
      offset.textContent = `UTC${sign}${String(Math.floor(absolute / 60)).padStart(2, "0")}:${String(absolute % 60).padStart(2, "0")}`;
    };
    updateClock();
    window.setInterval(updateClock, 1000);
  } else {
    city.textContent = copy.unknown;
    iana.textContent = "";
    time.textContent = "—";
    offset.textContent = "";
    confirm.disabled = true;
  }

  if (!telegram || !token) status.textContent = copy.preview;
  confirm.addEventListener("click", () => {
    if (!zone) return;
    if (!telegram || typeof telegram.sendData !== "function") {
      status.textContent = copy.unavailable;
      return;
    }
    if (!token) {
      status.textContent = copy.missingToken;
      return;
    }
    const payload = `${token}|${zone}`;
    if (new TextEncoder().encode(payload).length > 64) {
      status.textContent = copy.failed;
      return;
    }
    try {
      confirm.disabled = true;
      status.textContent = copy.sending;
      telegram.sendData(payload);
    } catch (_) {
      confirm.disabled = false;
      status.textContent = copy.failed;
    }
  });
})();
