// 列表页轻量轮询：有运行中构建时每 2 秒刷新，结束后停止。
(function () {
  if (document.querySelector('.state-running') === null) return;
  setInterval(function () {
    fetch('/api/state')
      .then(function (r) { return r.json(); })
      .then(function (state) {
        if (state.active_builds === 0) { location.reload(); return; }
        location.reload();
      })
      .catch(function () { /* 忽略单次轮询失败 */ });
  }, 2000);
})();
