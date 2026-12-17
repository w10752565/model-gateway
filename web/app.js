/* 公共前端工具：鉴权 fetch + token 管理 */
(function(){
  function token(){ return localStorage.getItem('gw_token') || ''; }

  // 所有控制台 API 请求自动带 Bearer token；401 时清凭证并跳登录
  async function api(path, opts){
    opts = opts || {};
    opts.headers = opts.headers || {};
    opts.headers['Content-Type'] = 'application/json';
    opts.headers['Authorization'] = 'Bearer ' + token();
    const res = await fetch(path, opts);
    if (res.status === 401) {
      localStorage.removeItem('gw_token');
      localStorage.removeItem('gw_user');
      if (location.pathname.indexOf('console') >= 0) location.href = '/login';
      throw new Error('UNAUTHORIZED');
    }
    return res.json();
  }

  function currentUser(){
    try { return JSON.parse(localStorage.getItem('gw_user') || 'null'); }
    catch(e){ return null; }
  }

  window.GW = { token, api, currentUser };
})();
