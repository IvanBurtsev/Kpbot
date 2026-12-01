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
