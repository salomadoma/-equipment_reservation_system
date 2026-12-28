const state = {
  actor: sessionStorage.getItem("cat-actor") || "admin-1",
  key: sessionStorage.getItem("cat-key") || "",
  page: location.pathname === "/dashboard" ? "analytics" : "overview",
  equipment: [],
  bookings: [],
  users: [],
  profile: null,
  favorites: [],
  filters: { search: "", category: "", status: "", start: "", end: "" },
};
const titles = {
  overview: "Обзор",
  bookings: "Заявки на оборудование",
  catalog: "Каталог оборудования",
  favorites: "Моё избранное",
  profile: "Мой профиль",
  analytics: "Использование сервиса",
};
const statuses = {
  pending: "На рассмотрении",
  needs_info: "Нужно уточнение",
  approved: "Одобрено",
  issued: "Выдано",
  overdue: "Просрочено",
  returned: "Возвращено",
  cancelled: "Отменено",
  rejected: "Отклонено",
  ready: "Исправно",
  maintenance: "Обслуживание",
};
const actions = {
  created: "Заявка создана",
  updated: "Заявка исправлена",
  approve: "Заявка одобрена",
  reject: "Заявка отклонена",
  needs_info: "Запрошено уточнение",
  issued: "Техника выдана",
  returned: "Техника возвращена",
  cancelled: "Заявка отменена",
  overdue: "Зафиксирована просрочка",
};
const content = document.querySelector("#page-content");
const $ = (selector) => document.querySelector(selector);
const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (char) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        char
      ],
  );
const isAdmin = () => state.profile?.role === "admin";
const localInput = (date) =>
  new Date(new Date(date).getTime() + 3 * 3600000).toISOString().slice(0, 16);
const dateText = (value) =>
  new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
const equipment = (id) => state.equipment.find((item) => item.id === id);
const bookingIds = (booking) => booking.equipment_ids?.length ? booking.equipment_ids : [booking.equipment_id];
const user = (id) => state.users.find((item) => item.id === id);
const badge = (status) =>
  `<span class="status ${escape(status)}">${escape(statuses[status] || status)}</span>`;
let editing = null;
let actionTarget = null;
let loadGeneration = 0;

async function api(path, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    "X-Actor-Id": state.actor,
    "X-Access-Key": state.key,
    ...options.headers,
  };
  const response = await fetch(path, { ...options, headers });
  if (!response.ok) {
    let message = "Сервис временно недоступен. Попробуйте обновить страницу.";
    try {
      const data = await response.json();
      message = Array.isArray(data.detail)
        ? data.detail.map((item) => item.msg).join("\n")
        : data.detail || message;
    } catch {
      /* Сохраняем понятное сообщение для ответа без JSON. */
    }
    if (response.status === 401) $("#access").hidden = false;
    throw new Error(message);
  }
  if (options.csv) return response.blob();
  return response.json();
}

function report(error) {
  $("#error").textContent = error.message;
  $("#error").hidden = false;
}

function toast(message) {
  $("#toast").textContent = message;
  $("#toast").hidden = false;
  setTimeout(() => {
    $("#toast").hidden = true;
  }, 3500);
}

async function load() {
  const generation = ++loadGeneration;
  $("#error").hidden = true;
  try {
    const [items, bookings, profile, favorites] = await Promise.all([
      api("/equipment"),
      api("/bookings"),
      api("/profile"),
      api("/favorites"),
    ]);
    const users = profile.role === "admin" ? await api("/directory") : [];
    if (generation !== loadGeneration) return;
    Object.assign(state, {
      equipment: items,
      bookings,
      profile,
      favorites,
      users,
    });
    $("#access").hidden = true;
    $("#actor").value = state.actor;
    document.querySelectorAll(".admin-only").forEach((element) => {
      element.hidden = !isAdmin();
    });
    $("#pending-count").textContent =
      bookings.filter((item) => item.status === "pending").length || "";
    document.querySelectorAll(".user-only").forEach((element) => {
      element.hidden = isAdmin();
    });
    if (isAdmin() && ["profile", "favorites"].includes(state.page))
      state.page = "overview";
    $("#new-booking").textContent = isAdmin()
      ? "Каталог техники →"
      : "+ Новая заявка";
    if (!isAdmin() && state.page === "analytics") state.page = "overview";
    await render();
  } catch (error) {
    if (generation === loadGeneration) report(error);
  }
}

function bookingTable(bookings) {
  if (!bookings.length)
    return '<div class="empty">Заявок пока нет. Создайте заявку из каталога техники.</div>';
  return `<div class="table-wrap"><table><thead><tr><th>ОБОРУДОВАНИЕ</th><th>ЗАЯВИТЕЛЬ</th><th>ЦЕЛЬ</th><th>ПЕРИОД · UTC+3</th><th>СТАТУС</th><th>ДЕЙСТВИЯ</th></tr></thead><tbody>${bookings
    .map((booking) => {
      const equipmentLines = bookingIds(booking).map((id) => {
        const item = equipment(id);
        const damaged = booking.damaged_equipment_ids?.includes(id);
        return `<div class="booking-item"><span class="equipment-title">${escape(item?.name || "Оборудование")}</span><span class="equipment-code">${escape(item?.inventory_code || id)}${damaged ? " · Повреждено при возврате" : ""}</span></div>`;
      }).join("");
      const owner = user(booking.student_id);
      const staff =
        owner?.user_type === "staff" ||
        (!isAdmin() && state.profile.user_type === "staff");
      const requesterName = owner?.display_name || state.profile.display_name;
      const showStaffLabel =
        staff && !["Сотрудник", "Сотрудник ЦАВТ"].includes(requesterName);
      const buttons = [
        `<button class="button secondary small" data-history="${booking.id}">История</button>`,
      ];
      if (isAdmin()) {
        if (booking.status === "pending")
          buttons.unshift(
            `<button class="button secondary small" data-action="approve" data-id="${booking.id}">Одобрить</button>`,
          );
        if (["pending", "needs_info"].includes(booking.status)) {
          buttons.push(
            `<button class="text-button" data-action="needs_info" data-id="${booking.id}">Уточнить</button><button class="text-button" data-action="reject" data-id="${booking.id}">Отклонить</button>`,
          );
        }
        if (booking.status === "approved")
          buttons.unshift(
            `<button class="button secondary small" data-action="issue" data-id="${booking.id}">Выдать</button>`,
          );
        if (["issued", "overdue"].includes(booking.status))
          buttons.unshift(
            `<button class="button secondary small" data-action="return" data-id="${booking.id}">Принять возврат</button>`,
          );
      } else {
        if (["pending", "needs_info"].includes(booking.status))
          buttons.unshift(
            `<button class="button secondary small" data-edit="${booking.id}">Изменить</button>`,
          );
        if (["pending", "needs_info", "approved"].includes(booking.status))
          buttons.push(
            `<button class="text-button" data-action="cancel" data-id="${booking.id}">Отменить</button>`,
          );
      }
      return `<tr><td>${equipmentLines}<span class="equipment-code">Заявка #${booking.id}</span></td><td>${escape(requesterName)}${showStaffLabel ? '<span class="role-label">Сотрудник</span>' : ""}</td><td class="booking-purpose">${escape(booking.purpose || "—")}</td><td>${dateText(booking.start_at)}<br><span class="muted">${dateText(booking.end_at)}</span></td><td>${badge(booking.status)}${booking.review_comment ? `<p class="form-note">${escape(booking.review_comment)}</p>` : ""}</td><td><div class="actions">${buttons.join("")}</div></td></tr>`;
    })
    .join("")}</tbody></table></div>`;
}

function bars(values, color = "#477a6e") {
  const max = Math.max(1, ...values.map(([, count]) => count));
  return (
    values
      .map(
        ([name, count]) =>
          `<div class="category-row"><span>${escape(name)}</span><div class="bar-track"><div class="bar-fill" style="width:${(100 * count) / max}%;background:${color}"></div></div><b>${count}</b></div>`,
      )
      .join("") || '<p class="empty">Пока нет данных</p>'
  );
}

function statistics() {
  const pending = state.bookings.filter((booking) =>
    ["pending", "needs_info"].includes(booking.status),
  ).length;
  const issued = state.bookings.filter((booking) =>
    ["issued", "overdue"].includes(booking.status),
  ).length;
  const overdue = state.bookings.filter(
    (booking) =>
      ["issued", "overdue"].includes(booking.status) &&
      new Date(booking.end_at) <= new Date(),
  ).length;
  const ready = state.equipment.filter((item) => item.available_now).length;
  return `<div class="stats"><div class="stat"><span class="stat-label">Ожидают решения</span><b class="stat-value">${pending}</b></div><div class="stat"><span class="stat-label">Оборудование на руках</span><b class="stat-value">${issued}</b></div><div class="stat"><span class="stat-label">Доступно сейчас</span><b class="stat-value">${ready}<small class="muted"> / ${state.equipment.length}</small></b></div><div class="stat alert"><span class="stat-label">Просроченные возвраты</span><b class="stat-value">${overdue}</b></div></div>`;
}

async function overview() {
  const waiting = state.bookings.filter((booking) =>
    ["pending", "needs_info", "overdue"].includes(booking.status),
  );
  waiting.sort(
    (a, b) =>
      Number(user(b.student_id)?.user_type === "staff") -
        Number(user(a.student_id)?.user_type === "staff") || a.id - b.id,
  );
  const counts = {};
  for (const booking of state.bookings) {
    for (const id of bookingIds(booking)) {
      const name = equipment(id)?.category || "Другое";
      counts[name] = (counts[name] || 0) + 1;
    }
  }
  const activity = isAdmin()
    ? await api("/admin/events")
    : await api("/notifications");
  content.innerHTML = `${statistics()}<div class="panel"><div class="panel-header"><h2>Требуют внимания</h2><button class="text-button" data-page="bookings">Все заявки →</button></div>${bookingTable(waiting.slice(0, 5))}</div><div class="split"><div class="panel"><div class="panel-header"><h2>Спрос по категориям</h2><span class="muted">За всё время</span></div>${bars(
    Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 6),
  )}</div><div class="panel"><div class="panel-header"><h2>Последние события</h2></div>${
    activity
      .slice(0, 4)
      .map(
        (event) =>
          `<div class="activity"><span class="activity-dot"></span><div><p>${escape(event.text || `${actions[event.action] || event.action} · #${event.booking_id}`)}</p><small>${dateText(event.at || event.created_at)}</small></div></div>`,
      )
      .join("") || '<p class="empty">Здесь появится история действий</p>'
  }</div></div>`;
}

function catalogCard(item, recommended = false) {
  const saved = state.favorites.some((favorite) => favorite.id === item.id);
  const available = item.available_for_period ?? item.available_now;
  const availabilityBadge =
    item.condition === "maintenance"
      ? badge("maintenance")
      : `<span class="status ${available ? "ready" : "issued"}">${available ? "Свободно" : "Занято"}</span>`;
  const reason =
    recommended && item.reason && item.reason !== "Доступно сейчас"
      ? `<br>${escape(item.reason)}`
      : "";
  const controls = isAdmin()
    ? ""
    : `
    <div class="actions">
      <button class="button secondary small" data-book="${item.id}"
        ${item.condition !== "ready" || !available ? "disabled" : ""}>Забронировать</button>
      <button class="text-button" data-favorite="${item.id}"
        aria-label="${saved ? "Убрать из избранного" : "В избранное"}">${saved ? "★" : "☆"}</button>
    </div>`;
  return `
    <article class="equipment-card">
      <div class="card-top"><span class="equipment-code">${escape(item.inventory_code)}</span>${availabilityBadge}</div>
      <h2>${escape(item.name)}</h2>
      <p>${escape(item.category)}${reason}</p>
      ${controls}
    </article>`;
}

async function catalog(favoritesOnly = false) {
  const categories = [...new Set(state.equipment.map((item) => item.category))];
  let items = state.equipment;
  if (state.filters.start && state.filters.end) {
    const params = new URLSearchParams({
      start_at: state.filters.start + ":00+03:00",
      end_at: state.filters.end + ":00+03:00",
    });
    items = await api("/equipment?" + params);
  }
  items = items.filter(
    (item) =>
      (!favoritesOnly ||
        state.favorites.some((favorite) => favorite.id === item.id)) &&
      (!state.filters.category || item.category === state.filters.category) &&
      `${item.inventory_code} ${item.name}`
        .toLowerCase()
        .includes(state.filters.search.toLowerCase()),
  );
  content.innerHTML = `<form class="filters" id="catalog-filters"><label class="search">Поиск<input name="search" placeholder="Название или инвентарный код" value="${escape(state.filters.search)}"></label><label>Категория<select name="category"><option value="">Все категории</option>${categories.map((category) => `<option ${state.filters.category === category ? "selected" : ""}>${escape(category)}</option>`).join("")}</select></label><label>Начало · UTC+3<input name="start" type="datetime-local" value="${escape(state.filters.start)}"></label><label>Возврат · UTC+3<input name="end" type="datetime-local" value="${escape(state.filters.end)}"></label><button class="button secondary">Проверить</button><button class="text-button" type="button" data-reset-filters>Сбросить</button></form><p class="muted">Найдено ${items.length}</p><div class="equipment-grid">${items.map((item) => catalogCard(item)).join("")}</div>${!items.length ? '<p class="empty">По этим условиям оборудование не найдено</p>' : ""}`;
}

function bookings() {
  const items = state.bookings.filter(
    (booking) =>
      !state.filters.status || booking.status === state.filters.status,
  );
  content.innerHTML = `<div class="filters"><label>Статус<select id="status-filter"><option value="">Все заявки</option>${Object.entries(
    statuses,
  )
    .filter(([key]) => !["ready", "maintenance"].includes(key))
    .map(
      ([key, label]) =>
        `<option value="${key}" ${state.filters.status === key ? "selected" : ""}>${label}</option>`,
    )
    .join(
      "",
    )}</select></label>${isAdmin() ? '<button class="button secondary" data-check-overdue>Проверить просрочки</button>' : ""}</div><div class="panel">${bookingTable(items)}</div>`;
}

async function profilePage() {
  if (isAdmin()) {
    state.page = "overview";
    return overview();
  }
  const profile = state.profile;
  const categories = [...new Set(state.equipment.map((item) => item.category))];
  const recommended = await api("/recommendations");
  content.innerHTML = `<div class="panel profile-form"><form id="profile-form"><label>Категория пользователя<select name="user_type"><option value="student" ${profile.user_type === "student" ? "selected" : ""}>Студент</option><option value="staff" ${profile.user_type === "staff" ? "selected" : ""}>Сотрудник</option></select></label><label>Интересующая техника<select name="preferred_category"><option value="">Все категории</option>${categories.map((category) => `<option ${profile.preferred_category === category ? "selected" : ""}>${escape(category)}</option>`).join("")}</select></label><label class="check-label"><input type="checkbox" name="subscribed" ${profile.subscribed ? "checked" : ""}>Получать уведомления о заявках</label><button class="button primary">Сохранить</button></form></div><div class="panel-header"><h2>Подбор для вас</h2></div><div class="equipment-grid">${recommended.map((item) => catalogCard(item, true)).join("")}</div>`;
}

async function analyticsPage() {
  const { bookings: rows, requests } = await api("/admin/analytics");
  function group(key, labels = {}) {
    const grouped = {};
    const seen = new Set();
    for (const row of rows) {
      if (key !== "category" && seen.has(row.booking_id)) continue;
      seen.add(row.booking_id);
      const label = labels[row[key]] || row[key];
      grouped[label] = (grouped[label] || 0) + 1;
    }
    return Object.entries(grouped);
  }
  content.innerHTML = `${statistics()}<div class="panel"><div class="panel-header"><h2>Экспорт данных</h2><button class="button primary" data-export>Скачать CSV</button></div></div><div class="split"><div class="panel"><h2>Статусы заявок</h2>${bars(group("status", statuses))}</div><div class="panel"><h2>Категории оборудования</h2>${bars(group("category"))}</div><div class="panel"><h2>Студенты и сотрудники</h2>${bars(group("user_type", { student: "Студенты", staff: "Сотрудники" }))}</div><div class="panel"><h2>Запросы к сервису</h2>${bars(["web", "telegram"].map((source) => [source === "web" ? "Веб-панель" : "Telegram", requests.filter((row) => row.source === source).reduce((sum, row) => sum + row.requests, 0)]))}</div></div>`;
}

async function render() {
  $("#page-title").textContent = titles[state.page];
  document
    .querySelectorAll(".nav")
    .forEach((button) =>
      button.classList.toggle("active", button.dataset.page === state.page),
    );
  const pages = {
    overview,
    bookings,
    catalog,
    favorites: () => catalog(true),
    profile: profilePage,
    analytics: analyticsPage,
  };
  await pages[state.page]();
}

function openBooking(id = null, editId = null) {
  if (isAdmin()) {
    state.page = "catalog";
    render().catch(report);
    return;
  }
  const form = $("#booking-form");
  form.reset();
  editing = editId;
  $("#form-error").textContent = "";
  $("#booking-title").textContent = editId
    ? `Изменить заявку #${editId}`
    : "Новая заявка";
  const booking = state.bookings.find((item) => item.id === editId);
  const selected = booking ? bookingIds(booking) : (id ? [id] : []);
  $("#booking-search").value = "";
  $("#booking-equipment").innerHTML = state.equipment
    .filter((item) => item.condition === "ready" || selected.includes(item.id))
    .map(
      (item) =>
        `<label class="check-label equipment-choice" data-search="${escape((item.inventory_code + " " + item.name).toLowerCase())}"><input type="checkbox" name="equipment_ids" value="${item.id}" ${selected.includes(item.id) ? "checked" : ""}><span><b>${escape(item.inventory_code)}</b> · ${escape(item.name)}</span></label>`,
    )
    .join("");
  updateSelectionCount();
  form.elements.start_at.value = booking
    ? localInput(booking.start_at)
    : state.filters.start || localInput(Date.now() + 5 * 60000);
  form.elements.end_at.value = booking
    ? localInput(booking.end_at)
    : state.filters.end || localInput(Date.now() + 125 * 60000);
  form.elements.purpose.value = booking?.purpose || "";
  $("#booking-dialog").showModal();
}

document.addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button || button.disabled) return;
  try {
    if (button.classList.contains("close-dialog"))
      button.closest("dialog").close();
    if (button.dataset.page) {
      state.page = button.dataset.page;
      await render();
    }
    if (button.hasAttribute("data-book"))
      openBooking(Number(button.dataset.book));
    if (button.dataset.edit) openBooking(null, Number(button.dataset.edit));
    if (button.dataset.history) {
      const events = await api(`/bookings/${button.dataset.history}/history`);
      const booking = state.bookings.find(
        (item) => item.id === Number(button.dataset.history),
      );
      $("#history-content").innerHTML =
        `<p class="form-note">${escape(booking.purpose)}</p>` +
        events
          .map(
            (item) =>
              `<div class="activity"><span class="activity-dot"></span><div><p>${escape(actions[item.action] || item.action)}</p>${item.note ? `<p>${escape(item.note)}</p>` : ""}<small>${dateText(item.at)}</small></div></div>`,
          )
          .join("");
      $("#history-dialog").showModal();
    }
    if (button.dataset.action) {
      actionTarget = {
        id: Number(button.dataset.id),
        action: button.dataset.action,
      };
      $("#action-title").textContent =
        {
          approve: "Одобрить",
          reject: "Отклонить",
          needs_info: "Запросить уточнение",
          issue: "Выдать технику",
          return: "Принять возврат",
          cancel: "Отменить",
        }[actionTarget.action] + ` · #${actionTarget.id}`;
      $("#action-comment").value = "";
      $("#action-comment").required = actionTarget.action === "needs_info";
      $("#action-comment-label").hidden = ["issue", "cancel"].includes(
        actionTarget.action,
      );
      $("#condition-label").hidden = actionTarget.action !== "return";
      $("#return-condition").value = "good";
      $("#return-damage").hidden = true;
      const target = state.bookings.find((item) => item.id === actionTarget.id);
      $("#return-damage-items").innerHTML = bookingIds(target).map((id) => {
        const item = equipment(id);
        return `<label class="check-label"><input type="checkbox" name="damaged_equipment_ids" value="${id}"><span>${escape(item?.inventory_code || id)} · ${escape(item?.name || "Оборудование")}</span></label>`;
      }).join("");
      $("#action-error").textContent = "";
      $("#action-dialog").showModal();
    }
    if (button.dataset.favorite) {
      const id = Number(button.dataset.favorite);
      const saved = state.favorites.some((item) => item.id === id);
      await api(`/favorites/${id}`, { method: saved ? "DELETE" : "PUT" });
      await load();
    }
    if (button.hasAttribute("data-check-overdue")) {
      const result = await api("/admin/jobs/overdue-check", { method: "POST" });
      toast(`Новых просрочек — ${result.newly_overdue}`);
      await load();
    }
    if (button.hasAttribute("data-export")) {
      const blob = await api("/admin/analytics/bookings.csv", { csv: true });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = "bookings.csv";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }
    if (button.hasAttribute("data-reset-filters")) {
      Object.assign(state.filters, {
        search: "",
        category: "",
        start: "",
        end: "",
      });
      await render();
    }
  } catch (error) {
    report(error);
  }
});

$("#booking-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector("[type=submit]");
  button.disabled = true;
  try {
    const selected = [...form.querySelectorAll('input[name="equipment_ids"]:checked')].map((input) => Number(input.value));
    if (!selected.length) throw new Error("Выберите хотя бы одну единицу оборудования");
    const body = {
      equipment_ids: selected,
      start_at: form.elements.start_at.value + ":00+03:00",
      end_at: form.elements.end_at.value + ":00+03:00",
      purpose: form.elements.purpose.value,
    };
    await api(editing ? `/bookings/${editing}` : "/bookings", {
      method: editing ? "PATCH" : "POST",
      body: JSON.stringify(body),
    });
    $("#booking-dialog").close();
    state.page = "bookings";
    await load();
    toast("Заявка отправлена на рассмотрение");
  } catch (error) {
    $("#form-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$("#action-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.target.querySelector(".primary");
  button.disabled = true;
  try {
    const { id, action } = actionTarget;
    const comment = $("#action-comment").value.trim();
    let path = `/bookings/${id}/${action}`;
    let body;
    if (["approve", "reject", "needs_info"].includes(action)) {
      path = `/bookings/${id}/decision`;
      body = { decision: action, comment };
    }
    if (action === "return") {
      body = { condition: $("#return-condition").value, comment };
      const damaged = [...$("#return-damage-items").querySelectorAll('input:checked')].map((input) => Number(input.value));
      if (body.condition === "damaged" && !damaged.length)
        throw new Error("Отметьте повреждённые единицы оборудования");
      body.damaged_equipment_ids = body.condition === "damaged" ? damaged : [];
    }
    await api(path, {
      method: "POST",
      body: body ? JSON.stringify(body) : undefined,
    });
    $("#action-dialog").close();
    await load();
    toast("Изменение сохранено");
  } catch (error) {
    $("#action-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

content.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    if (event.target.id === "catalog-filters") {
      const values = Object.fromEntries(new FormData(event.target));
      if (Boolean(values.start) !== Boolean(values.end))
        throw new Error("Укажите начало и конец периода");
      Object.assign(state.filters, values);
      await render();
    }
    if (event.target.id === "profile-form") {
      const form = event.target;
      await api("/profile", {
        method: "PATCH",
        body: JSON.stringify({
          user_type: form.elements.user_type.value,
          preferred_category: form.elements.preferred_category.value,
          subscribed: form.elements.subscribed.checked,
        }),
      });
      await load();
      toast("Профиль сохранён");
    }
  } catch (error) {
    report(error);
  }
});
content.addEventListener("change", (event) => {
  if (event.target.id === "status-filter") {
    state.filters.status = event.target.value;
    render().catch(report);
  }
});
$("#actor").value = state.actor;
$("#actor").addEventListener("change", async (event) => {
  state.actor = event.target.value;
  sessionStorage.setItem("cat-actor", state.actor);
  content.innerHTML = '<p class="empty">Загружаем рабочее пространство…</p>';
  state.page = "overview";
  await load();
});
$("#access-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  state.key = $("#access-key").value;
  sessionStorage.setItem("cat-key", state.key);
  await load();
});
$("#refresh").addEventListener("click", load);
$("#new-booking").addEventListener("click", () => openBooking());
function updateSelectionCount() {
  $("#booking-selection").textContent = `Выбрано: ${$("#booking-equipment").querySelectorAll('input:checked').length}`;
}
$("#booking-equipment").addEventListener("change", updateSelectionCount);
$("#booking-search").addEventListener("input", (event) => {
  const search = event.target.value.trim().toLowerCase();
  $("#booking-equipment").querySelectorAll(".equipment-choice").forEach((label) => {
    label.hidden = !label.dataset.search.includes(search);
  });
});
$("#return-condition").addEventListener("change", (event) => {
  $("#return-damage").hidden = event.target.value !== "damaged";
});
load();
