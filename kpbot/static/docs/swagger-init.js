// Инициализация Swagger UI локальными файлами: без CDN и без inline-скрипта,
// иначе CSP `script-src 'self'` блокирует страницу /api/docs.
window.addEventListener("load", function () {
  if (!window.SwaggerUIBundle) return;
  window.ui = window.SwaggerUIBundle({
    url: "/api/openapi.json",
    dom_id: "#swagger-ui",
    deepLinking: true,
    presets: [window.SwaggerUIBundle.presets.apis],
    layout: "BaseLayout",
    tryItOutEnabled: true,
    requestInterceptor: function (request) {
      // API закрыт ключом; подсказка в интерфейсе, чтобы не искать её в README.
      request.headers["X-API-Key"] = request.headers["X-API-Key"] || "";
      return request;
    }
  });
});
