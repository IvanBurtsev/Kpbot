// Загрузка файла: перетаскивание, кнопка «Выбрать файл» и кнопка отправки.
// Раньше «Загрузить прайс» без файла просто отправляла форму: браузер ругался
// на пустое обязательное поле и прокручивал к зоне — со стороны «кнопка ничего
// не делает». Теперь она открывает выбор файла, а отправка ждёт файл.
(function () {
  document.querySelectorAll("[data-dropzone]").forEach(function (zone) {
    var input = zone.querySelector('input[type="file"]');
    if (!input) return;
    var form = zone.closest("form");
    var submit = form ? form.querySelector("[data-file-submit]") : null;
    var opener = form ? form.querySelector("[data-file-open]") : null;
    var name = zone.querySelector(".dz-file");

    function hasFile() {
      return !!(input.files && input.files[0]);
    }

    function showFile() {
      var file = input.files && input.files[0];
      if (!file) {
        if (name) name.textContent = "";
        zone.classList.remove("has-file");
        return;
      }
      if (!name) {
        name = document.createElement("span");
        name.className = "dz-file small";
        zone.appendChild(name);
      }
      var size = file.size > 1024 * 1024
        ? (file.size / 1024 / 1024).toFixed(1) + " МБ"
        : Math.max(1, Math.round(file.size / 1024)) + " КБ";
      name.textContent = file.name + " · " + size;
      zone.classList.add("has-file");
    }

    function sync() {
      showFile();
      if (submit) {
        submit.disabled = !hasFile();
        submit.title = hasFile() ? "" : "Сначала выберите файл";
      }
    }

    if (opener) {
      opener.addEventListener("click", function (event) {
        event.preventDefault();
        input.click();
      });
    }
    if (submit) submit.disabled = !hasFile();
    if (form) {
      form.addEventListener("submit", function (event) {
        // Пустая отправка — это просьба выбрать файл, а не ошибка формы.
        if (!hasFile()) {
          event.preventDefault();
          input.click();
        }
      });
    }

    ["dragenter", "dragover"].forEach(function (event) {
      zone.addEventListener(event, function (e) {
        e.preventDefault();
        zone.classList.add("drag");
      });
    });
    ["dragleave", "dragend", "drop"].forEach(function (event) {
      zone.addEventListener(event, function (e) {
        e.preventDefault();
        zone.classList.remove("drag");
      });
    });
    zone.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files.length) {
        input.files = e.dataTransfer.files;
        sync();
      }
    });
    input.addEventListener("change", sync);
    sync();
  });
})();

// Свайп по шапке между разделами. Зона — только навигация, поэтому таблицы и
// карточки остаются прокручиваемыми: жест по контенту страницу не листает.
(function () {
  var nav = document.querySelector(".nav");
  if (!nav) return;
  var links = Array.prototype.slice.call(nav.querySelectorAll('a[href^="/ui"]'));
  if (links.length < 2) return;
  var current = links.findIndex(function (link) {
    return link.classList.contains("active");
  });
  if (current < 0) return;

  var startX = 0;
  var startY = 0;
  var tracking = false;
  var THRESHOLD = 50;

  nav.addEventListener(
    "touchstart",
    function (event) {
      if (event.touches.length !== 1) return;
      // Палец на кнопке «Выйти» или на форме — это не перелистывание.
      if (event.target.closest && event.target.closest("button, form")) {
        tracking = false;
        return;
      }
      var touch = event.touches[0];
      startX = touch.clientX;
      startY = touch.clientY;
      tracking = true;
    },
    { passive: true }
  );

  nav.addEventListener(
    "touchmove",
    function (event) {
      if (!tracking || event.touches.length !== 1) return;
      var touch = event.touches[0];
      var dx = touch.clientX - startX;
      var dy = touch.clientY - startY;
      // Горизонтальный жест забираем себе, вертикальный отдаём прокрутке.
      if (Math.abs(dx) > 12 && Math.abs(dx) > Math.abs(dy)) {
        event.preventDefault();
      }
    },
    { passive: false }
  );

  nav.addEventListener(
    "touchend",
    function (event) {
      if (!tracking) return;
      tracking = false;
      var touch = event.changedTouches[0];
      var dx = touch.clientX - startX;
      var dy = touch.clientY - startY;
      if (Math.abs(dx) < THRESHOLD || Math.abs(dx) < Math.abs(dy) * 1.5) return;
      var next = dx < 0 ? current + 1 : current - 1;
      if (next < 0 || next >= links.length) return;
      window.location.href = links[next].getAttribute("href");
    },
    { passive: true }
  );
})();

// Подсказка «справа есть ещё пункты» для прокручиваемого меню на телефоне.
// Без неё обрезанный пункт выглядит как обрезанный, а не как продолжение
// (B-072). Класс считаем по факту переполнения: на планшете, где всё влезло,
// затемнения не будет.
(function () {
  var nav = document.querySelector(".nav");
  if (!nav) return;
  function update() {
    var more = nav.scrollWidth > nav.clientWidth + 1;
    var atEnd = nav.scrollLeft + nav.clientWidth >= nav.scrollWidth - 2;
    var atStart = nav.scrollLeft <= 1;
    nav.classList.toggle("can-scroll", more && !atEnd);
    // После прокрутки к активному пункту (B-084) слева остаются разделы:
    // гасим и левый край, чтобы обрез читался как продолжение, а не как «ерка».
    nav.classList.toggle("can-scroll-left", more && !atStart);
  }
  nav.addEventListener("scroll", update, { passive: true });
  window.addEventListener("resize", update);
  update();
})();

// Текущий раздел должен быть виден в шапке. Меню на телефоне прокручивается, и
// последние пункты («Подключение», «Админка») остаются за правым краем: на
// странице «Админка» не подсвечен ни один пункт, и человек не видит, где он, и
// не находит раздел (B-084). Прокручиваем меню к активному пункту один раз при
// загрузке (и после смены ширины/шрифта), по центру видимой части; у последнего
// пункта прокрутка сама упирается в правый край.
(function () {
  // Меню и вкладки админки на телефоне прокручиваются одинаково: активный
  // пункт должен быть виден, иначе «Заказы ЛК» за правым краем выглядят как
  // отсутствие выбранной вкладки.
  var scrollers = [document.querySelector(".nav"), document.querySelector(".tabs")];
  scrollers.forEach(function (box) {
    if (!box) return;
    var active = box.querySelector("a.active");
    if (!active) return;

    function reveal() {
      // Всё влезло целиком — прокручивать нечего.
      if (box.scrollWidth <= box.clientWidth + 1) return;
      var boxRect = box.getBoundingClientRect();
      var linkRect = active.getBoundingClientRect();
      if (linkRect.left >= boxRect.left && linkRect.right <= boxRect.right) return;
      var delta = linkRect.left - boxRect.left - (box.clientWidth - linkRect.width) / 2;
      box.scrollLeft = Math.max(0, box.scrollLeft + delta);
    }

    reveal();
    // Шрифты могут догрузиться позже и изменить ширину пунктов.
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(reveal).catch(function () {});
    }
    window.addEventListener("resize", reveal);
  });
})();

// Счётчик «пришло ещё N» для открытой вкладки «Заявки»: страница не
// перезагружается сама, чтобы не потерять фильтры и прокрутку, но менеджер
// должен видеть, что пришли новые письма (B-075). Тянем только число.
(function () {
  var box = document.querySelector("[data-fresh-url]");
  if (!box) return;
  var url = box.getAttribute("data-fresh-url");
  var count = box.querySelector("[data-fresh-count]");
  var word = box.querySelector("[data-fresh-word]");
  var reload = box.querySelector("[data-fresh-reload]");
  var POLL_MS = 30000;

  function plural(number) {
    var n10 = number % 10;
    var n100 = number % 100;
    if (n10 === 1 && n100 !== 11) return "заявка";
    if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return "заявки";
    return "заявок";
  }

  function show(number) {
    if (count) count.textContent = String(number);
    if (word) word.textContent = plural(number);
    box.hidden = number <= 0;
  }

  function check() {
    // Фоновая вкладка не опрашивает сервер: зачем трафик, если никто не смотрит.
    if (document.hidden) return;
    fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (data && typeof data.new === "number") show(data.new);
      })
      .catch(function () {
        // Сеть пропала или сессия кончилась — следующий опрос повторит.
      });
  }

  if (reload) reload.addEventListener("click", function () { window.location.reload(); });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) check();
  });
  window.setInterval(check, POLL_MS);
  check();
})();

// Поиск позиции прайса в карточке заявки. Сервер отдаёт только топ-20
// совпадений, поэтому страница не зависит от размера прайса: раньше в каждой
// строке лежал <select> со всеми 10 000 позициями (десятки мегабайт HTML).
(function () {
  document.querySelectorAll("input[data-sku-search]").forEach(function (input) {
    var list = document.getElementById(input.getAttribute("list"));
    if (!list) return;
    var timer = null;
    var lastQuery = "";

    input.addEventListener("input", function () {
      var query = input.value.trim();
      if (query.length < 2 || query === lastQuery) return;
      clearTimeout(timer);
      timer = setTimeout(function () {
        lastQuery = query;
        fetch("/ui/prices/search?q=" + encodeURIComponent(query) + "&limit=20", {
          headers: { Accept: "application/json" },
          credentials: "same-origin"
        })
          .then(function (response) {
            return response.ok ? response.json() : [];
          })
          .then(function (items) {
            list.innerHTML = "";
            items.forEach(function (item) {
              var option = document.createElement("option");
              option.value = item.sku;
              option.label = item.name + " (" + item.unit + ") — " + item.price;
              list.appendChild(option);
            });
          })
          .catch(function () {
            /* подсказки не критичны: поле остаётся обычным вводом */
          });
      }, 180);
    });
  });
})();

// Подтверждение опасных действий. Inline-обработчики (onsubmit="...") запрещены
// политикой CSP (script-src 'self'), поэтому подтверждение живёт здесь: без него
// «Заблокировать пользователя» срабатывало сразу по клику.
(function () {
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) return;
      var question = form.getAttribute("data-confirm");
      if (question && !window.confirm(question)) {
        event.preventDefault();
      }
    });
  });
})();

// То же для отдельной кнопки внутри формы: «Удалить» стоит рядом с
// «Сохранить» и отправляет ту же форму через formaction. Подтверждение на всей
// форме запрещало бы и сохранение, поэтому вопрос задаётся по кнопке.
(function () {
  document.querySelectorAll("button[data-confirm]").forEach(function (button) {
    button.addEventListener("click", function (event) {
      var question = button.getAttribute("data-confirm");
      if (question && !window.confirm(question)) {
        event.preventDefault();
      }
    });
  });
})();

// Enter в <select> не отправляет форму: Chrome оставляет фокус на селекте и
// открывает/закрывает список. В админке роль и статус выбирают селектом, и
// человек ждёт, что Enter сохранит выбор, — раньше приходилось целиться в
// маленькую кнопку «Роль». Отправляем ту же форму, что и кнопка рядом.
(function () {
  document.querySelectorAll("form select").forEach(function (select) {
    select.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" || event.isComposing) {
        return;
      }
      var form = select.form;
      if (!form) {
        return;
      }
      event.preventDefault();
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.submit();
      }
    });
  });
})();

// Обратный отсчёт на странице блокировки входа. Сервер присылает, сколько
// секунд осталось, — а тикать должно в браузере: иначе человек видит одно и то
// же «Попробуйте через 16 секунд», пока сам не обновит страницу.
// Считаем от момента загрузки к Date.now(): в фоновой вкладке таймер
// «засыпает», а по часам время всё равно идёт.
(function () {
  var node = document.querySelector("[data-countdown]");
  if (!node) return;

  var total = parseInt(node.getAttribute("data-countdown"), 10);
  if (!isFinite(total) || total <= 0) return;
  var started = Date.now();

  function plural(n, one, few, many) {
    var n10 = n % 10;
    var n100 = n % 100;
    if (n10 === 1 && n100 !== 11) return one;
    if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
    return many;
  }

  function human(seconds) {
    if (seconds < 90) {
      return seconds + " " + plural(seconds, "секунду", "секунды", "секунд");
    }
    var minutes = Math.floor(seconds / 60);
    var rest = seconds % 60;
    var text = minutes + " " + plural(minutes, "минуту", "минуты", "минут");
    if (rest > 0) {
      text += " " + rest + " " + plural(rest, "секунду", "секунды", "секунд");
    }
    return text;
  }

  function tick() {
    var left = total - Math.floor((Date.now() - started) / 1000);
    if (left <= 0) {
      // Время вышло — показываем чистую форму без «заблокировано».
      window.location.replace("/ui/login");
      return;
    }
    node.textContent = human(left);
  }

  tick();
  window.setInterval(tick, 250);
  document.addEventListener("visibilitychange", tick);
})();
