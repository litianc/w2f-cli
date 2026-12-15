"use strict";
const $ = selector => document.querySelector(selector);
const main = $("main"), tools = $("#tools"), modal = $("dialog");
const admin = location.pathname === "/console/admin";
let auth, session, busy = false;
const errors = {
  invalid_invitation: "邀请码已使用、过期或被撤销。请索取新码。",
  login_unavailable: "账号名已使用。若刚注册过，请直接登录。",
  invalid_request: "请检查输入格式与长度后重试。",
  invalid_csrf: "页面验证已过期。请刷新页面再操作。",
  confirmation_failed: "口令不正确，请重新确认。",
  quota_exceeded: "应用名额已满。请删除旧应用或联系管理员。",
  application_changed: "应用已变更，请刷新后核对。",
  application_unavailable: "应用不可用，请检查是否已登记或停用。",
  binding_conflict: "来源已绑定或授权已失效。请刷新并核对设备。",
  member_unconfirmed: "无法确认成员。请核对邮箱及应用可见范围。",
  target_unconfirmed: "无法验证目标。请核对群 ID、机器人在群状态与权限。",
  creation_unconfirmed: "建群结果不明。请先在飞书核对，避免重复创建。",
  not_found: "记录不可用。请刷新后重试。"
};

// UI strings from remote data always become text nodes. Strip bidirectional overrides.
function el(tag, props, ...children) {
  const node = document.createElement(tag);
  Object.assign(node, props);
  for (const child of children.flat()) {
    if (child != null) node.append(child instanceof Node ? child :
      String(child).replace(/[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, ""));
  }
  return node;
}
const section = (...parts) => el("section", {}, ...parts);
const line = (...parts) => el("div", {className: "line"},
  parts.map(part => typeof part === "string" ? el("span", {}, part) : part));
const hint = text => el("p", {}, text);
const heading = text => el("h2", {}, text);
const small = text => el("small", {}, text);
const short = id => id.slice(0, 6) + "…" + id.slice(-4);
const when = date => date ? new Date(date).toLocaleString("zh-CN", {hour12: false}) : "暂无";
const field = (label, input) => input.type === "checkbox" ? el("label", {}, input, label) : el("label", {}, label, input);
const input = (type = "text", props = {}) => el("input", {type, required: true, autocomplete: "off", ...props});
const button = (text, run, className = "") => el("button", {
  type: "button", className, onclick: () => act(run)
}, text);
const primary = (label, run) => button(label, run, "primary");
function form(label, run, ...controls) {
  return el("form", {autocomplete: "off", onsubmit: e => {
    e.preventDefault();
    act(run);
  }}, ...controls, el("button", {type: "submit", className: "primary"}, label));
}
function note(text = "", bad = false) {
  $("#message").textContent = text;
  $("#message").className = bad ? "bad" : "";
}
async function act(run) {
  if (busy) return;
  busy = true;
  main.inert = tools.inert = true;
  note("正在处理…");
  try {
    await run();
    if ($("#message").textContent === "正在处理…") note();
  } catch (error) {
    if (error.status === 401) {
      if (admin) adminLogin();
      else {
        signedOut();
        try { session = await api("/browser"); } catch { session = null; }
      }
    }
    note(error.user || "连接异常。请刷新核对结果，避免重复建群或体检。", true);
  } finally {
    busy = false;
    main.inert = tools.inert = false;
  }
}
async function api(path, method = "GET", body) {
  const headers = admin ? {Authorization: auth, "X-W2F-Admin": "1"} : {"X-W2F-Browser": "1"};
  if (!admin && session && method !== "GET") headers["X-W2F-CSRF"] = session.csrf;
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/v05" + (admin ? "/admin" : "") + path, {
    method, headers, credentials: admin ? "omit" : "same-origin", cache: "no-store",
    mode: "same-origin", redirect: "error", body: JSON.stringify(body)
  });
  const data = await response.json();
  if (!response.ok) {
    const user = response.status === 401 ? "登录已失效或账号口令不正确，请重新登录。" :
      response.status === 429 ? "操作过于频繁，请一分钟后重试。" :
      errors[data.error] || "操作未确认。请刷新核对结果，写入飞书后请先在群内检查。";
    throw {status: response.status, user};
  }
  return data;
}
function ask(title, description, run, ...fields) {
  modal.replaceChildren(heading(title), hint(description),
    form("确认" + title, () => { modal.close(); modal.replaceChildren(); return run(); }, ...fields),
    button("取消", () => { modal.close(); modal.replaceChildren(); }));
  modal.showModal();
}
modal.oncancel = () => modal.replaceChildren();
function adminLogin() {
  auth = null;
  document.title = "W2F · 接入管理";
  $("#title").textContent = "接入管理";
  tools.replaceChildren();
  const user = input(), password = input("password");
  main.replaceChildren(section(heading("管理员登录"), form("管理员登录", async () => {
    auth = "Basic " + btoa(user.value + ":" + password.value);
    password.value = "";
    await management();
  }, field("管理员账号", user), field("管理员口令", password))));
}
async function management() {
  const [invites, health, quotas] = await Promise.all([api("/invitations"), api("/health"), api("/quotas")]);
  tools.replaceChildren(button("刷新", management), button("退出管理", adminLogin));
  const box = el("div", {});
  const invite = primary("签发邀请码", async () => {
    const result = await api("/invitations", "POST", {});
    box.replaceChildren(hint("仅显示一次，请私下交给受邀人。有效至 " + when(result.expires_at)),
      el("code", {id:"invite"}, result.code), button("隐藏邀请码", management));
    invite.disabled = true;
    note("邀请码已签发");
  });
  main.replaceChildren(section(heading("一次性邀请"), hint("每个码仅可注册一个账号，15 分钟内有效。"),
    invite, box, ...invites.map(i => {
      const status = i.redeemed ? "已使用" : i.revoked ? "已撤销" : new Date(i.expires_at) <= new Date() ? "已过期" : "";
      return line(short(i.id), small(when(i.expires_at)), status || button("撤销邀请", async () => {
        await api("/invitations/" + i.id, "DELETE");
        await management();
        note("邀请已撤销");
      }));
    })), section(heading("健康与配额"), hint(health.tenants + " 个租户 · " + health.sessions + " 个有效会话"),
    ...quotas.map(q => {
      const limit = input("number", {min:1, max:10, value:q.app_limit});
      return line(el("code", {}, q.tenant_id),
        form("保存配额", async () => {
          await api("/quotas/" + q.tenant_id, "PUT", {app_limit:Number(limit.value)});
          await management();
          note("配额已保存");
        }, field("应用名额", limit)),
        button(q.limited ? "解除限流" : "限流 10 分钟", () => ask(q.limited ? "解除限流" : "限流",
          "租户 " + short(q.tenant_id) + "。限流期间投递将退避，待投内容可能过期。", async () => {
            await api("/limits/" + q.tenant_id, "PUT", {limited:!q.limited});
            await management();
            note("限流设置已更新");
          })));
    })));
}
if (admin) { adminLogin(); note(); }

let step = 0, timer, ticket;
const steps = ["飞书应用", "配对设备", "选群绑定", "投递状态"];
function signedOut(register = false) {
  clearInterval(timer);
  ticket = null;
  tools.replaceChildren();
  const login = input("text", {minLength:3, maxLength:64, pattern:"[a-z0-9_.\\-]{3,64}", autocapitalize:"none"});
  const password = input("password", {minLength:12, maxLength:256});
  const code = input("password", {minLength:43, maxLength:43});
  main.replaceChildren(el("section", {className:"entry"},
    small("微信 → 飞书"), el("h1", {}, register ? "用邀请开启镜像" : "登录镜像设置"),
    hint(register ? "每个邀请码只能使用一次。注册后，所有群默认关闭。" : "使用受邀注册的账号，管理自己的应用和设备。"),
    form(register ? "注册并登录" : "登录", async () => {
      const body = {login:login.value, password:password.value};
      if (register) body.code = code.value;
      password.value = code.value = "";
      session = await api(register ? "/redeem" : "/login", "POST", body);
      await show(0);
      note(register ? "注册成功。先登记自己的飞书应用。" : "登录成功");
    }, register && field("邀请码", code) || null, field("登录名", login),
    register ? small("3–64 位小写字母、数字、点、下划线或短横线") : null,
    field("登录口令", password), register ? small("请设置至少 12 位口令") : null),
    button(register ? "已有账号，去登录" : "邀请码注册", () => signedOut(!register))));
}
async function boot() {
  session = await api("/browser");
  if (session.tenant_id) await show(0);
  else signedOut();
}
async function resetSession() {
  // Clear the old account immediately. Render the next login form once, after CSRF bootstrap.
  clearInterval(timer);
  ticket = session = null;
  main.replaceChildren();
  tools.replaceChildren();
  await boot();
}
async function leave(path) {
  await api(path, "DELETE");
  await resetSession();
  note("已安全退出");
}
async function show(index) {
  const current = await api("/session");
  // Another tab might have switched accounts. Never submit a stale form under a new session.
  if (session.csrf !== current.csrf) {
    signedOut();
    throw {user:"账号已切换，请重新加载页面。"};
  }
  session = current;
  const apps = await api("/apps");
  const devices = index ? await api("/devices") : [];
  const bindings = index > 1 ? await api("/bindings") : [];
  if (index !== 1) {
    clearInterval(timer);
    ticket = null;
  }
  const content = index === 0 ? applications(apps) : index === 1 ? pairing(devices) :
    index === 2 ? await selection(devices, apps, bindings) : await statusView(devices, bindings);
  step = index;
  tools.replaceChildren(button("刷新", () => show(step)), button("退出登录", () => leave("/session")));
  const nav = el("nav", {}, steps.map((name, i) => button((i+1) + " " + name,
    () => show(i), index === i ? "active" : "")));
  main.replaceChildren(nav, ...content, el("details", {}, el("summary", {}, "账号与数据"),
    hint("当前租户 " + short(session.tenant_id)), line(button("退出所有会话", () => leave("/sessions")),
      button("清除本租户数据", erase, "danger"))));
  window.scrollTo(0, 0);
}
async function change(path, method, body, message, destination = step) {
  await api(path, method, body);
  await show(destination);
  note(message);
}
const checkNames = {
  token:"应用授权", lookup_id:"邮箱查人", create_chat:"创建测试群",
  add_member:"添加成员", message_and_resource:"消息与资源"
};
const states = {
  verified:"通过", permission_denied:"权限不足", requires_side_effects:"需确认写入",
  not_checked:"未检查", rejected:"被拒绝", unavailable:"服务不可用", unconfirmed:"未确认"
};
const scopes = {
  token:"应用凭据", lookup_id:"contact:user.id:readonly", create_chat:"im:chat:create",
  add_member:"im:chat.members:write_only", message_and_resource:"im:resource、im:message:send_as_bot"
};
function preflight(path) {
  const email = input("email", {required:false, maxLength:254, placeholder:"选填，不填写将跳过查人和加人"});
  const consent = input("checkbox", {required:false});
  const result = el("div", {});
  const full = primary("完整体检", () => check(true));
  full.disabled = true;
  consent.onchange = () => { full.disabled = !consent.checked; };
  async function check(write) {
    if (write && !consent.checked || !email.reportValidity()) return;
    const body = {email:email.value || null, confirm_side_effects:write};
    email.value = "";
    consent.checked = false;
    full.disabled = true;
    result.replaceChildren();
    const data = await api(path + "/preflight", "POST", body);
    for (const [key, name] of Object.entries(checkNames)) {
      const state = data[key];
      result.append(line(name, el("strong", {className:state === "verified" ? "good" : ""}, states[state] || "未确认"),
        state === "permission_denied" ? small(data.missing_scopes?.[key] ?
          "缺少权限 " + data.missing_scopes[key].join("、") : "请核对 " + scopes[key]) : null));
    }
    note(Object.values(data).every(x => x === "verified") ? "五项均通过" :
      write ? "请核对未通过项。结果未知时先查看飞书，避免重复写入。" : "只读检查完成，未建群或发消息。");
  }
  return el("div", {}, field("飞书邮箱", email), button("只读体检", () => check(false)),
    field("我已获同意，允许新建测试群、拉人、上传图片和文件、发送测试消息。飞书侧不会自动清理。", consent), full, result);
}
function applications(apps) {
  const items = [section(heading("登记自建应用"), hint("在飞书开放平台启用机器人并发布应用，从凭证页获取以下两项。已用 " +
    apps.length + " / " + session.app_limit + " 个名额。"))];
  if (apps.length < session.app_limit) {
    const id = input("text", {placeholder:"cli_…", maxLength:132, autocapitalize:"none"});
    const secret = input("password", {minLength:12, maxLength:512});
    items[0].append(form("登记应用", async () => {
      const body = {app_id:id.value, app_secret:secret.value};
      id.value = secret.value = "";
      await change("/apps", "POST", body, "已加密保存。建议先做只读体检。");
    }, field("App ID", id), field("App Secret", secret)));
  }
  for (const app of apps) {
    const path = "/apps/" + app.id;
    const revision = app.revision;
    const toggle = app.enabled ? "禁用" : "启用";
    items.push(section(heading(app.masked_app_id + " · 已加密"), hint(app.enabled ? "已启用" : "已禁用"),
      app.enabled ? preflight(path) : null,
      el("details", {}, el("summary", {}, "管理应用"), line(
        button("轮换凭据", () => {
          const secret = input("password", {minLength:12, maxLength:512});
          ask("轮换", "轮换后关联绑定立即失效，需重新绑定。", () => {
            const app_secret = secret.value;
            secret.value = "";
            return change(path + "/credentials", "POST", {revision, app_secret}, "凭据已轮换，请重新体检。");
          }, field("新 App Secret", secret));
        }),
        button(toggle, () => ask(toggle, "禁用会令关联绑定失效，重新启用后需再次绑定。", () =>
          change(path + "/state", "POST", {revision, enabled:!app.enabled}, "应用已" + toggle))),
        button("删除应用", () => ask("删除应用", "永久删除该应用、关联绑定和投递记录，不删除飞书群。", () =>
          change(path, "DELETE", null, "应用已删除")), "danger")))));
  }
  if (apps.length) items.push(primary("下一步 · 配对设备", () => show(1)));
  return items;
}
function erase() {
  const confirm = input(), password = input("password");
  ask("清除", "永久删除本租户账号、应用凭据、设备、配对码、白名单、绑定、文本与媒体回执及去重引用。全部登录和设备立即失效。已发请求无法撤回，飞书群、设备本地数据与备份不在清理范围。", async () => {
    const body = {confirm:confirm.value, password:password.value};
    password.value = "";
    const data = await api("/account/erase", "POST", body);
    await resetSession();
    note("本租户已清除。移除 " + data.apps + " 个应用、" + data.devices + " 台设备、" + data.bindings + " 条绑定。");
  }, field("输入“清除本租户”", confirm), field("再次输入登录口令", password));
}
if (!admin) act(boot);
window.addEventListener("pagehide", () => {
  main.replaceChildren();
  tools.replaceChildren();
  modal.replaceChildren();
  clearInterval(timer);
  auth = session = ticket = null;
});
window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });

function pairing(devices) {
  const active = devices.filter(d => d.enabled);
  const box = el("div", {});
  const command = 'python -m client --state-dir "$PRIVATE_STATE" pair --reader "$READER" --url "' +
    location.origin + '" --ca-file "$CA_FILE" --code-file "$TICKET_FILE"';
  function renderTicket() {
    clearInterval(timer);
    if (!ticket) {
      box.replaceChildren(primary("生成六位码", async () => {
        ticket = await api("/pairings", "POST", {});
        renderTicket();
        note("仅供本人使用。六位码与请求 ID 须一起交给客户端。");
      }));
      return;
    }
    const countdown = small("");
    const update = () => {
      const left = Math.ceil((Date.parse(ticket.expires_at) - Date.now()) / 1000);
      if (left <= 0) {
        ticket = null;
        renderTicket();
        note("配对码已过期。请刷新核对设备，未配对可重新生成。");
      } else countdown.textContent = "剩余 " + Math.floor(left/60) + " 分 " + left%60 + " 秒";
    };
    box.replaceChildren(line(el("strong", {id:"code"}, ticket.code), countdown),
      hint("配对请求 ID"), el("code", {id:"request"}, ticket.id),
      hint("仅在私有目录保存配对票，权限设为 0600，配对后删除。命令中的变量需指向本机私有目录、读取器、CA 和票文件。"),
      line(button("保存配对票", () => {
        const url = URL.createObjectURL(new Blob([JSON.stringify(ticket)], {type:"application/json"}));
        el("a", {href:url, download:"w2f-ticket.json"}).click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        note("请将票文件设为仅本人可读写（0600），不要与客户端状态文件混用。");
      }), button("撤销配对码", async () => {
        await api("/pairings/" + ticket.id, "DELETE");
        ticket = null;
        renderTicket();
        note("配对码已撤销");
      })), el("code", {}, command),
      button("复制配对命令", async () => {
        await navigator.clipboard.writeText(command);
        note("已复制命令，不含配对码。");
      }), button("已配对，核对设备", async () => {
        clearInterval(timer);
        ticket = null;
        await show(1);
      }));
    timer = setInterval(update, 1000);
    update();
  }
  renderTicket();
  return [section(heading("连接采集客户端"), hint("配对码五分钟内一次有效。配对不会自动选择任何群。"), box),
    section(heading("我的设备"), active.length ? null : hint("暂无有效设备。完成配对后刷新查看。"),
      active.map(d => line("设备 " + short(d.id), small(d.online ? "在线" : "暂无心跳"),
        small("授权至 " + when(d.expires_at)), button("吊销设备", () => ask("吊销设备",
          "设备 " + short(d.id) + " 与关联绑定立即失效。再次使用需重新配对。", () =>
            change("/devices/" + d.id, "DELETE", null, "设备已吊销")), "danger")))),
    primary("下一步 · 选群绑定", () => show(2))];
}

async function selection(devices, apps, bindings) {
  const duration = session.binding_minutes === 1440 ? "24 小时" : session.binding_minutes + " 分钟";
  const enabled = apps.filter(a => a.enabled);
  const items = [section(heading("仅绑定已同意的来源"),
    hint("先在已配对的客户端用 pair-sources 提交同意清单，再刷新。按客户端返回的摘要核对来源。默认全关，每次只授权一个群。"))];
  let found = false;
  for (const device of devices.filter(d => d.enabled)) {
    const sources = await api("/devices/" + device.id + "/sources");
    for (const source of sources) {
      found = true;
      const binding = bindings.find(b => b.enabled && b.device_id === device.id && b.source_ref === source);
      const title = heading("设备 " + short(device.id) + " · 来源 " + short(source));
      if (binding) {
        const path = "/bindings/" + binding.id;
        items.push(section(title, hint("目标 " + short(binding.chat_id) + (binding.paused ? " · 已暂停" : " · 已启用") + " · 授权至 " + when(binding.expires_at)),
          line(button(binding.paused ? "恢复投递" : "暂停投递", () =>
            change(path + "/state", "POST", {paused:!binding.paused}, binding.paused ? "已恢复投递" : "已暂停投递")),
            binding.paused ? null : button("手动续期", () => ask("续期",
              "重新验证来源 " + short(source) + " 和目标 " + short(binding.chat_id) +
              "。从现在起计算 " + duration + "，保留更晚的有效期限，最晚到设备到期。待投内容不续期。", () =>
                change(path + "/renew", "POST", {confirmed:true}, "已续期，请核对授权截止时间。"))),
            button("解绑", () => ask("解绑", "停止该来源的采集授权与投递。原绑定的积压不会迁移，已发请求无法撤回。", () =>
              change(path, "DELETE", null, "绑定已解除")), "danger"))));
      } else if (!enabled.length) {
        items.push(section(title, hint("请先登记并启用飞书应用。")));
      } else {
        const allow = input("checkbox");
        const app = el("select", {}, enabled.map(a => el("option", {value:a.id}, a.masked_app_id)));
        const chat = input("text", {placeholder:"oc_…", maxLength:131, autocapitalize:"none"});
        const create = input("checkbox", {required:false});
        const email = input("email", {disabled:true, maxLength:254});
        const member = field("本人飞书邮箱", email);
        member.hidden = true;
        const target = field("目标群 ID", chat);
        create.onchange = () => {
          chat.disabled = target.hidden = create.checked;
          email.disabled = member.hidden = !create.checked;
        };
        items.push(section(title, form("建立绑定", () => {
          const chosen = enabled[app.selectedIndex];
          const body = {device_id:device.id, source_ref:source, application_id:chosen.id,
            revision:chosen.revision, confirmed:true};
          if (create.checked) body.email = email.value;
          else body.chat_id = chat.value;
          ask("绑定", "授权来源 " + short(source) + " 通过 " + chosen.masked_app_id +
            (create.checked ? " 新建飞书私有群并邀请该邮箱对应成员。建群后无法自动回滚。" : " 投递到 " + chat.value + "。") +
            "绑定最长有效 " + duration + "，不超过设备期限。客户端首次运行 relay 只记录起点，之后开始镜像。", () =>
              change(create.checked ? "/bindings/create" : "/bindings", "POST", body, "已绑定。请在客户端运行 relay。", 3));
        }, field("授权来源 " + short(source), allow), field("发送应用", app),
        field("新建飞书群并邀请本人", create), target, member, small("绑定已有目标前，请先将机器人加入内部普通群。"))));
      }
    }
  }
  if (!found) items.push(section(heading("暂无来源"), hint("尚未配对，或客户端未选择任何群。"), button("查看设备", () => show(1))));
  return items;
}

async function statusView(devices, bindings) {
  const rows = await api("/delivery");
  const items = [section(heading("最近 24 小时"), hint("文本分片含占位消息，媒体原件单独统计。最近同步为分片接收时间。待补仅含云端已登记的任务。"),
    devices.filter(d => d.enabled).map(d => line("设备 " + short(d.id), d.online ? "在线" : "暂无心跳",
      small("最近心跳 " + when(d.last_seen_at)))))];
  if (!bindings.length) items.push(section(heading("暂无绑定"), hint("绑定白名单来源后，在客户端运行 relay。"),
    button("去选群", () => show(2))));
  for (const binding of bindings) {
    const list = rows.filter(row => row.kind === "text" && row.binding_id === binding.id);
    const media = rows.find(row => row.kind === "media" && row.binding_id === binding.id);
    const count = (...states) => list.filter(r => states.includes(r.state)).reduce((sum, r) => sum + r.count, 0);
    const last = Math.max(...list.map(r => Date.parse(r.last_received_at)));
    const state = !binding.enabled ? "已解绑或过期" : binding.paused ? "已暂停" : "已启用";
    items.push(section(heading("绑定 " + short(binding.id) + " · " + state),
      hint("授权至 " + when(binding.expires_at)),
      list.length ? small("最近同步 " + when(last)) : hint("暂无投递"),
      line(el("strong", {className:"good"}, "成功 " + count("delivered")),
        "待补 " + count("received", "retry"), "失败 " + count("expired", "failed"), "待核对 " + count("unknown")),
      media ? heading("媒体原件 · 单独计数") : null,
      media ? line("成功 " + media.delivered, "待补 " + media.pending, "失败 " + media.failed,
        "待核对 " + media.unknown, ...media.error_codes) : null,
      count("unknown") ? hint("unknown · 结果未知，请先在飞书核对，勿重复发送。") : null,
      count("failed") ? hint("failed · 请核对机器人权限和目标群。") : null,
      count("expired") ? hint("expired · 已超过投递期限。") : null,
      count("retry") ? hint("retry · 客户端等待重试。") : null));
  }
  return items;
}
