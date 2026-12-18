/* 公共前端工具：鉴权 fetch + token 管理 */
(function(){
  function token(){ return localStorage.getItem('gw_token') || ''; }

  // 所有控制台 API 请求自动带 Bearer token；401 时清凭证并跳登录
  // 关键：每个请求必须带超时（Render 冷启动/慢接口会挂起），否则 loadAll 卡死、页面全空
  async function api(path, opts){
    opts = opts || {};
    opts.headers = opts.headers || {};
    opts.headers['Content-Type'] = 'application/json';
    opts.headers['Authorization'] = 'Bearer ' + token();
    const ms = opts.timeout || 12000;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), ms);
    try {
      const res = await fetch(path, Object.assign({}, opts, { signal: ctrl.signal }));
      if (res.status === 401) {
        localStorage.removeItem('gw_token');
        localStorage.removeItem('gw_user');
        if (location.pathname.indexOf('console') >= 0) location.href = '/login';
        throw new Error('UNAUTHORIZED');
      }
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function currentUser(){
    try { return JSON.parse(localStorage.getItem('gw_user') || 'null'); }
    catch(e){ return null; }
  }

  window.GW = { token, api, currentUser };
})();
