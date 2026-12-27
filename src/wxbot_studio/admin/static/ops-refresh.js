// ops-refresh.js · 运维页的刷新按钮（同源、无数据；CSP script-src 'self' 要求外链）
// 只做一件事：带 CSRF 双提交 POST /ops/refresh，然后回到 /ops。

(function () {
  "use strict";

  var button = document.getElementById("ops-refresh");
  var status = document.getElementById("ops-refresh-status");
  if (!button) { return; }

  function say(text) {
    if (status) { status.textContent = text; }
  }

  button.addEventListener("click", function () {
    button.disabled = true;
    say("正在重新巡检…");
    window.AdminUI.api("/ops/refresh", { method: "POST" }).then(function () {
      window.location.assign("/ops?refreshed=1");
    }).catch(function (error) {
      button.disabled = false;
      say("刷新失败：" + (error && error.status ? "HTTP " + error.status : "网络错误"));
    });
  });
})();
