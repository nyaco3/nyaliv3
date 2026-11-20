/* ============================================================
   Generative UI v1 · 独立 DSL 解析器与白名单解释器
   不编译 JavaScript；语法树、值、调用能力与资源预算均由本模块管理。
   浏览器 / Node 共用 API，无 DOM、网络及第三方依赖。
   ============================================================ */
(function () {
  "use strict";

  const LIMITS = Object.freeze({
    source: 60000, depth: 64, nodes: 3000, steps: 20000,
    array: 1000, string: 16000, fields: 256, hooks: 64, calls: 32,
  });
  const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
  const TAGS = Object.freeze({
    box: ["border", "radius", "padding", "gap"],
    title: ["size"], caption: [], text: [],
    grid: ["columns", "gap"], "grid-item": [],
    input: ["value", "onChange", "placeholder", "disabled"],
    textarea: ["value", "onChange", "placeholder", "disabled"],
    slider: ["min", "max", "step", "value", "onChange", "disabled"],
    button: ["onClick", "disabled"], select: ["value", "onChange", "disabled"],
    option: ["value"], checkbox: ["checked", "onChange", "disabled"],
    Chart: ["content"],
  });
  const BAD_KEYS = new Set([
    "__proto__", "prototype", "constructor", "toString", "valueOf",
    "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable", "toLocaleString",
    "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__",
  ]);
  const RESERVED = new Set([
    "this", "new", "import", "export", "await", "async", "function", "class",
    "let", "var", "const", "return", "for", "while", "do", "if", "else",
    "switch", "try", "throw", "delete", "typeof", "void", "instanceof", "in",
    "yield", "of", "break", "continue", "true", "false", "null", "undefined",
    "globalThis", "global", "window", "document", "self", "process", "require",
    "module", "eval", "Function", "fetch", "XMLHttpRequest", "WebSocket",
  ]);
  const BUILTIN_NAMES = new Set(["GenUI", "DIL", "Math", "Number", "String", "issueNewTurn"]);
  const PRECEDENCE = Object.freeze({
    "||": 1, "&&": 2, "==": 3, "!=": 3, "===": 3, "!==": 3,
    "<": 4, ">": 4, "<=": 4, ">=": 4,
    "+": 5, "-": 5, "*": 6, "/": 6, "%": 6,
  });

  function fail(message) { throw new Error("GenUI: " + message); }
  function safeKey(key) {
    if (typeof key !== "string" || BAD_KEYS.has(key) || key.startsWith("__")) {
      fail("禁止的属性键");
    }
    if (key.length > LIMITS.string) fail("属性键过长");
    return key;
  }
  function binding(name) {
    safeKey(name);
    if (RESERVED.has(name) || BUILTIN_NAMES.has(name)) fail("禁止绑定标识符 " + name);
    return name;
  }
  function checkTag(tag) { if (!own(TAGS, tag)) fail("未知组件 " + tag); }
  function checkAttr(tag, name) {
    safeKey(name);
    if (!TAGS[tag].includes(name)) fail("未知属性 " + tag + "." + name);
  }

  /* ---------- 有界手写词法 / 语法分析 ---------- */
  class Parser {
    constructor(source) {
      if (typeof source !== "string") fail("source 必须是字符串");
      if (source.length > LIMITS.source) fail("源长度预算耗尽");
      this.s = source;
      this.i = 0;
      this.count = 0;
      this.depth = 0;
    }
    enter() { if (++this.depth > LIMITS.depth) fail("解析深度预算耗尽"); }
    leave() { this.depth--; }
    node(kind, fields = {}) {
      if (++this.count > LIMITS.nodes) fail("AST 节点预算耗尽");
      return { kind, ...fields };
    }
    skip() { while (this.i < this.s.length && /\s/.test(this.s[this.i])) this.i++; }
    token() {
      let p = this.i;
      while (p < this.s.length && /\s/.test(this.s[p])) p++;
      const start = p;
      const c = this.s[p];
      if (p >= this.s.length) return { v: "<eof>", type: "eof", end: p };
      if (c === "'" || c === '"') {
        p++;
        let value = "";
        let closed = false;
        while (p < this.s.length) {
          let ch = this.s[p++];
          if (ch === c) { closed = true; break; }
          if (ch === "\n" || ch === "\r") fail("字符串中不能直接换行");
          if (ch === "\\") {
            ch = this.s[p++];
            const escapes = { n: "\n", r: "\r", t: "\t", b: "\b", f: "\f", v: "\v", "0": "\0", "\\": "\\", "'": "'", '"': '"' };
            if (ch === "u" || ch === "x") {
              const width = ch === "u" ? 4 : 2;
              const digits = this.s.slice(p, p + width);
              if (digits.length !== width || !/^[0-9a-fA-F]+$/.test(digits)) fail("非法转义");
              value += String.fromCharCode(parseInt(digits, 16));
              p += width;
            } else if (own(escapes, ch)) value += escapes[ch];
            else fail("不支持的转义");
          } else value += ch;
          if (value.length > LIMITS.string) fail("字符串长度预算耗尽");
        }
        if (!closed) fail("字符串未闭合");
        return { type: "string", v: value, end: p };
      }
      if (/[0-9]/.test(c) || (c === "." && /[0-9]/.test(this.s[p + 1] || ""))) {
        const match = /^(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?/.exec(this.s.slice(p));
        const value = Number(match[0]);
        if (!Number.isFinite(value)) fail("数字必须有限");
        return { type: "number", v: value, end: p + match[0].length };
      }
      if (/[A-Za-z_$]/.test(c)) {
        p++;
        while (p < this.s.length && /[A-Za-z0-9_$]/.test(this.s[p])) p++;
        return { type: "id", v: this.s.slice(start, p), end: p };
      }
      for (const op of ["===", "!==", "=>", "==", "!=", "<=", ">=", "&&", "||"]) {
        if (this.s.startsWith(op, p)) return { type: "op", v: op, end: p + op.length };
      }
      if ("()[]{}.,:;?+-*/%!<>=|&".includes(c)) return { type: "op", v: c, end: p + 1 };
      fail("非法语法字符，位置 " + p);
    }
    peek(value) {
      const t = this.token();
      return value === undefined ? t : t.type !== "string" && t.type !== "number" && t.v === value;
    }
    next() { const t = this.token(); this.i = t.end; return t; }
    eat(value) { if (!this.peek(value)) return false; this.next(); return true; }
    expect(value) { if (!this.eat(value)) fail("预期 " + value + "，位置 " + this.i); }
    name() {
      const t = this.next();
      if (t.type !== "id") fail("预期标识符");
      return binding(t.v);
    }
    parse() {
      const body = [];
      this.skip();
      if (this.s.startsWith("{@body", this.i)) {
        this.i += 6;
        while (!this.eat("}")) {
          this.expect("const");
          if (this.eat("[")) {
            const value = this.name();
            this.expect(",");
            const setter = this.name();
            if (value === setter) fail("重复绑定");
            this.expect("]"); this.expect("=");
            this.expect("DIL"); this.expect("."); this.expect("useState"); this.expect("(");
            const init = this.expression();
            this.expect(")"); this.expect(";");
            body.push(this.node("hook", { value, setter, init }));
            if (body.filter((n) => n.kind === "hook").length > LIMITS.hooks) fail("hook 数量预算耗尽");
          } else {
            const name = this.name();
            this.expect("=");
            const value = this.expression();
            this.expect(";");
            body.push(this.node("const", { name, value }));
          }
        }
      }
      const children = this.markup(null);
      if (this.i !== this.s.length) fail("多余内容");
      const ast = this.node("program", { body, children });
      // 递归调用深度之外，另查二元链 / 成员链等非递归构造的实际 AST 深度。
      const pending = [[ast, 0]];
      while (pending.length) {
        const [item, level] = pending.pop();
        if (!item || typeof item !== "object") continue;
        const depth = level + (item.kind ? 1 : 0);
        if (depth > LIMITS.depth) fail("AST 深度预算耗尽");
        for (const value of Object.values(item)) {
          if (value && typeof value === "object") pending.push([value, depth]);
        }
      }
      return ast;
    }
    markup(parent) {
      this.enter();
      const children = [];
      while (this.i < this.s.length) {
        if (this.s.startsWith("</", this.i)) {
          if (!parent) fail("多余结束标签");
          this.i += 2;
          const name = this.xmlName(); this.skip();
          if (name !== parent || this.s[this.i++] !== ">") fail("标签不匹配");
          this.leave();
          return children;
        }
        const c = this.s[this.i];
        if (c === "<") children.push(this.element());
        else if (c === "{") {
          this.i++;
          const value = this.expression();
          this.expect("}");
          children.push(this.node("interpolation", { value }));
        } else {
          const start = this.i;
          while (this.i < this.s.length && !"<{".includes(this.s[this.i])) this.i++;
          const value = this.s.slice(start, this.i);
          if (value.length > LIMITS.string) fail("文本长度预算耗尽");
          children.push(this.node("text", { value }));
        }
      }
      if (parent) fail("标签未闭合 " + parent);
      this.leave();
      return children;
    }
    xmlName() {
      const match = /^[A-Za-z][A-Za-z0-9-]*/.exec(this.s.slice(this.i));
      if (!match) fail("非法标签 / 属性名");
      this.i += match[0].length;
      return match[0];
    }
    element() {
      this.i++;
      const tag = this.xmlName();
      checkTag(tag);
      const attrs = [];
      const names = new Set();
      while (true) {
        const previous = this.i;
        this.skip();
        if (this.s.startsWith("/>", this.i)) {
          this.i += 2;
          return this.node("element", { tag, attrs, children: [] });
        }
        if (this.s[this.i] === ">") {
          this.i++;
          return this.node("element", { tag, attrs, children: this.markup(tag) });
        }
        if (this.i === previous) fail("属性之间需要空白");
        const name = this.xmlName();
        checkAttr(tag, name);
        if (names.has(name)) fail("重复属性 " + name);
        names.add(name);
        const afterName = this.i;
        this.skip();
        let value = this.node("literal", { value: true });
        if (this.s[this.i] === "=") {
          this.i++; this.skip();
          if (this.s[this.i] === "{") {
            this.i++; value = this.expression(); this.expect("}");
          } else {
            const token = this.next();
            if (token.type !== "string") fail("属性值需要引号或表达式");
            value = this.node("literal", { value: token.v });
          }
        } else this.i = afterName;
        attrs.push({ name, value });
      }
    }
    expression(min = 0) {
      this.enter();
      let left = this.prefix();
      while (true) {
        if (this.eat(".")) {
          const key = this.next();
          if (key.type !== "id") fail("成员名必须是标识符");
          safeKey(key.v);
          left = this.node("member", { object: left, key: this.node("literal", { value: key.v }) });
        } else if (this.eat("[")) {
          const key = this.expression(); this.expect("]");
          left = this.node("member", { object: left, key });
        } else if (this.eat("(")) {
          const args = this.list(")");
          left = this.node("call", { callee: left, args });
        } else {
          const token = this.peek();
          const op = token.v;
          const precedence = token.type === "op" && own(PRECEDENCE, op) ? PRECEDENCE[op] : -1;
          if (precedence < min || precedence < 0) break;
          this.next();
          left = this.node("binary", { op, left, right: this.expression(precedence + 1) });
        }
      }
      if (min === 0 && this.eat("?")) {
        const yes = this.expression(); this.expect(":");
        left = this.node("conditional", { test: left, yes, no: this.expression() });
      }
      this.leave();
      return left;
    }
    list(end) {
      const items = [];
      if (this.eat(end)) return items;
      do {
        if (items.length >= LIMITS.array) fail("列表长度预算耗尽");
        items.push(this.expression());
        if (this.eat(end)) return items;
        this.expect(",");
      } while (!this.eat(end));
      return items;
    }
    prefix() {
      const t = this.next();
      if (t.type === "number" || t.type === "string") return this.node("literal", { value: t.v });
      if (t.v === "true" || t.v === "false" || t.v === "null") {
        return this.node("literal", { value: t.v === "null" ? null : t.v === "true" });
      }
      if (["!", "+", "-"].includes(t.v)) return this.node("unary", { op: t.v, value: this.expression(7) });
      if (t.v === "[") return this.node("array", { items: this.list("]") });
      if (t.v === "{") {
        const fields = [];
        const keys = new Set();
        if (!this.eat("}")) {
          do {
            if (fields.length >= LIMITS.fields) fail("对象字段预算耗尽");
            const key = this.next();
            if (!["id", "string", "number"].includes(key.type)) fail("不支持计算对象键 / 对象方法");
            const name = safeKey(String(key.v));
            if (keys.has(name)) fail("重复对象字段");
            keys.add(name);
            let value;
            if (this.eat(":")) value = this.expression();
            else {
              if (key.type !== "id") fail("非法对象简写");
              binding(name);
              value = this.node("identifier", { name });
            }
            fields.push({ name, value });
            if (this.eat("}")) break;
            this.expect(",");
          } while (!this.eat("}"));
        }
        return this.node("object", { fields });
      }
      if (t.v === "(") {
        const saved = this.i;
        const params = [];
        let candidate = true;
        if (!this.eat(")")) {
          while (true) {
            const param = this.next();
            if (param.type !== "id") { candidate = false; break; }
            params.push(param.v);
            if (params.length > LIMITS.fields) fail("参数数量预算耗尽");
            if (this.eat(")")) break;
            if (!this.eat(",")) { candidate = false; break; }
          }
        }
        if (candidate && this.eat("=>")) {
          params.forEach(binding);
          return this.arrow(params);
        }
        this.i = saved;
        const value = this.expression(); this.expect(")");
        return value;
      }
      if (t.type === "id") {
        safeKey(t.v);
        if (RESERVED.has(t.v)) fail("禁止的标识符 " + t.v);
        if (this.eat("=>")) { binding(t.v); return this.arrow([t.v]); }
        return this.node("identifier", { name: t.v });
      }
      fail("不支持的表达式，位置 " + this.i);
    }
    arrow(params) {
      if (new Set(params).size !== params.length) fail("重复箭头参数");
      if (!this.eat("{")) return this.node("arrow", { params, value: this.expression(), body: null });
      const body = [];
      while (!this.eat("}")) {
        if (this.eat("const")) {
          const name = this.name(); this.expect("=");
          const value = this.expression(); this.expect(";");
          body.push(this.node("const", { name, value }));
        } else if (this.eat("return")) {
          const value = this.peek(";") || this.peek("}") ? this.node("literal", { value: null }) : this.expression();
          if (!this.eat(";") && !this.peek("}")) fail("return 后需要分号");
          body.push(this.node("return", { value }));
        } else {
          const value = this.expression();
          if (!this.eat(";") && !this.peek("}")) fail("表达式语句后需要分号");
          body.push(this.node("statement", { value }));
        }
      }
      return this.node("arrow", { params, value: null, body });
    }
  }

  class Env {
    constructor(parent = null) { this.parent = parent; this.values = new Map(); }
    set(name, value) {
      if (this.values.has(name)) fail("重复声明 " + name);
      this.values.set(name, value);
    }
    get(name) {
      if (this.values.has(name)) return this.values.get(name);
      if (this.parent) return this.parent.get(name);
      fail("未知标识符 " + name);
    }
  }

  /* ---------- 有界白名单解释器；宿主函数永不进入 DSL 值域 ---------- */
  function create(source, options = {}) {
    const program = new Parser(source).parse();
    const capabilities = new WeakMap();
    let slots = [];
    let initialized = false;
    let busy = false;
    let notifying = false;
    const onUpdate = typeof options.onUpdate === "function" ? options.onUpdate : null;
    const issueNewTurn = typeof options.issueNewTurn === "function" ? options.issueNewTurn : null;

    function context(phase, trusted = false) {
      return { phase, trusted, remaining: LIMITS.steps, calls: 0, outputNodes: 0, active: new Set(), staged: slots.slice(), message: null };
    }
    function step(ctx, amount = 1) {
      ctx.remaining -= amount;
      if (ctx.remaining < 0) fail("执行预算耗尽");
    }
    function cap(kind, fields = {}) {
      const value = Object.freeze(Object.create(null));
      capabilities.set(value, { kind, ...fields });
      return value;
    }
    function info(value) {
      return value !== null && typeof value === "object" ? capabilities.get(value) : undefined;
    }
    function ordinary(value) { if (info(value)) fail("不透明函数 / 能力不能作为普通值"); return value; }
    function scalar(value) {
      ordinary(value);
      if (value !== null && !["string", "number", "boolean"].includes(typeof value)) fail("运算只接受原始值");
      return value;
    }
    function number(value) {
      const result = Number(scalar(value));
      if (!Number.isFinite(result)) fail("数字必须有限");
      return result;
    }
    function finite(value) { if (!Number.isFinite(value)) fail("运算结果必须有限"); return value; }
    function string(value, ctx) {
      const result = String(scalar(value));
      if (result.length > LIMITS.string) fail("字符串长度预算耗尽");
      step(ctx, result.length);
      return result;
    }
    function textLimit(value, ctx) {
      if (value.length > LIMITS.string) fail("字符串长度预算耗尽");
      step(ctx, value.length);
      return value;
    }
    function truth(value) { ordinary(value); return !!value; }

    // 宿主参数、状态、普通属性及图表数据只能穿过这个深拷贝数据闸门。
    // 只读自有 data descriptor，不读取 getter，不调用 toJSON / 迭代器。
    function data(value, ctx, depth = 0, seen = new Set()) {
      step(ctx);
      if (depth > LIMITS.depth) fail("值深度预算耗尽");
      ordinary(value);
      if (value === null || typeof value === "boolean") return value;
      if (typeof value === "number") return finite(value);
      if (typeof value === "string") return textLimit(value, ctx);
      if (typeof value !== "object") fail("不是安全数据值");
      if (seen.has(value)) fail("不支持循环数据");
      seen.add(value);
      const proto = Object.getPrototypeOf(value);
      const array = Array.isArray(value);
      if (array ? proto !== Array.prototype : proto !== null && proto !== Object.prototype) fail("只允许普通数据对象");
      let output;
      if (array) {
        // 先读不可访问器化的 length，避免为超大宿主数组复制全部 descriptor。
        const length = Object.getOwnPropertyDescriptor(value, "length").value;
        if (length > LIMITS.array) fail("数组长度预算耗尽");
        const keys = Reflect.ownKeys(value);
        if (keys.some((key) => typeof key !== "string")) fail("不支持 Symbol 字段");
        if (keys.length !== length + 1) fail("不支持稀疏数组 / 自定义数组字段");
        output = [];
        for (let i = 0; i < length; i++) {
          const d = Object.getOwnPropertyDescriptor(value, String(i));
          if (!d || !own(d, "value")) fail("禁止 getter / 稀疏数组");
          output.push(data(d.value, ctx, depth + 1, seen));
        }
      } else {
        const keys = Reflect.ownKeys(value);
        if (keys.length > LIMITS.fields) fail("对象字段预算耗尽");
        output = {};
        for (const key of keys) {
          safeKey(key); step(ctx, key.length);
          const d = Object.getOwnPropertyDescriptor(value, key);
          if (!d || !own(d, "value")) fail("禁止 getter");
          output[key] = data(d.value, ctx, depth + 1, seen);
        }
      }
      seen.delete(value);
      return Object.freeze(output);
    }
    function ensureEvent(ctx) {
      if (ctx.phase !== "event" || !ctx.trusted) fail("副作用仅允许在 trusted 事件处理阶段");
    }
    function arity(args, min, max = min) {
      if (args.length < min || args.length > max) fail("调用参数数量错误");
    }
    function index(value) {
      const n = number(value);
      if (!Number.isSafeInteger(n)) fail("索引必须是安全整数");
      return n;
    }
    function member(value, key, ctx) {
      step(ctx);
      if (typeof key === "number") key = String(index(key));
      safeKey(key);
      const capability = info(value);
      if (capability) {
        if (capability.kind !== "namespace" || !own(capability.members, key)) fail("能力成员不可访问");
        return capability.members[key];
      }
      if (Array.isArray(value) || typeof value === "string") {
        if (key === "length") return value.length;
        if (/^(0|[1-9][0-9]*)$/.test(key)) {
          const i = Number(key);
          if (!Number.isSafeInteger(i) || i >= value.length) fail("索引越界");
          return value[i];
        }
        const methods = Array.isArray(value)
          ? ["map", "filter", "slice", "join"]
          : ["trim", "toLowerCase", "toUpperCase", "slice", "includes"];
        if (!methods.includes(key)) fail("未知数据方法 " + key);
        return cap("method", { receiver: value, name: key });
      }
      if (value !== null && typeof value === "object" && own(value, key)) return value[key];
      fail("未知自有属性 " + key);
    }
    function method(meta, args, ctx) {
      const value = meta.receiver;
      const name = meta.name;
      step(ctx, value.length);
      if (name === "map" || name === "filter") {
        arity(args, 1);
        if (!info(args[0]) || info(args[0]).kind !== "closure") fail("回调必须为内部箭头函数");
        const result = [];
        for (let i = 0; i < value.length; i++) {
          step(ctx);
          const mapped = invoke(args[0], [value[i], i, value], ctx);
          if (name === "map") result.push(data(mapped, ctx));
          else if (truth(mapped)) result.push(value[i]);
        }
        return Object.freeze(result);
      }
      if (name === "slice") {
        arity(args, 0, 2);
        const start = args.length ? index(args[0]) : 0;
        const end = args.length > 1 ? index(args[1]) : value.length;
        const result = value.slice(start, end);
        return typeof result === "string" ? textLimit(result, ctx) : Object.freeze(result);
      }
      if (name === "join") {
        arity(args, 0, 1);
        const sep = args.length ? string(args[0], ctx) : ",";
        let result = "";
        for (let i = 0; i < value.length; i++) {
          const item = string(value[i], ctx);
          if (result.length + item.length + (i ? sep.length : 0) > LIMITS.string) fail("字符串长度预算耗尽");
          if (i) result += sep;
          result += item;
        }
        return textLimit(result, ctx);
      }
      if (name === "includes") {
        arity(args, 1, 2);
        return value.includes(string(args[0], ctx), args.length > 1 ? index(args[1]) : 0);
      }
      arity(args, 0);
      if (name === "trim") return textLimit(value.trim(), ctx);
      if (name === "toLowerCase") return textLimit(value.toLowerCase(), ctx);
      if (name === "toUpperCase") return textLimit(value.toUpperCase(), ctx);
      fail("未知方法");
    }
    function invoke(fn, args, ctx) {
      step(ctx);
      const meta = info(fn);
      if (!meta) fail("只能调用内部白名单函数");
      if (++ctx.calls > LIMITS.calls) fail("调用深度预算耗尽");
      try {
        if (meta.kind === "closure") {
          if (ctx.active.has(fn)) fail("禁止递归调用");
          ctx.active.add(fn);
          try {
            const env = new Env(meta.env);
            meta.ast.params.forEach((name, i) => env.set(name, i < args.length ? args[i] : null));
            if (meta.ast.value) return evaluate(meta.ast.value, env, ctx);
            for (const stmt of meta.ast.body) {
              step(ctx);
              const value = evaluate(stmt.value, env, ctx);
              if (stmt.kind === "const") env.set(stmt.name, value);
              else if (stmt.kind === "return") return value;
            }
            return null;
          } finally { ctx.active.delete(fn); }
        }
        if (meta.kind === "setter") {
          ensureEvent(ctx); arity(args, 1);
          let value = args[0];
          if (info(value) && info(value).kind === "closure") value = invoke(value, [ctx.staged[meta.slot]], ctx);
          if (!Object.is(value, ctx.staged[meta.slot])) ctx.staged[meta.slot] = data(value, ctx);
          return null;
        }
        if (meta.kind === "issue") {
          ensureEvent(ctx); arity(args, 1);
          if (ctx.message !== null) fail("每个事件最多调用一次 issueNewTurn");
          if (typeof args[0] !== "string") fail("issueNewTurn 需要字符串");
          if (!args[0].trim() || args[0].length > 8192) fail("issueNewTurn 消息必须非空且不超过 8192 字符");
          if (!issueNewTurn) fail("未配置 issueNewTurn");
          ctx.message = data(args[0], ctx);
          return null; // 只暂存意图，事务和通知成功后才调用宿主。
        }
        if (meta.kind === "hook") fail("useState 仅允许顶层 @body 解构声明");
        if (meta.kind === "method") return method(meta, args, ctx);
        if (meta.kind === "number") { arity(args, 0, 1); return args.length ? number(args[0]) : 0; }
        if (meta.kind === "string") { arity(args, 0, 1); return args.length ? string(args[0], ctx) : ""; }
        if (meta.kind === "math") {
          const variadic = meta.name === "min" || meta.name === "max";
          arity(args, 1, variadic ? LIMITS.array : 1);
          const values = args.map(number);
          step(ctx, values.length);
          return finite(Math[meta.name](...values));
        }
        fail("这个能力不可调用");
      } finally { ctx.calls--; }
    }
    function binary(op, a, b, ctx) {
      ordinary(a); ordinary(b);
      if (["===", "!=="].includes(op)) return op === "===" ? a === b : a !== b;
      scalar(a); scalar(b);
      if (op === "==" || op === "!=") {
        // 原始值间兼容常见 DSL 比较；绝不对对象做宿主隐式转换。
        const result = a == b; // eslint-disable-line eqeqeq
        return op === "==" ? result : !result;
      }
      if (op === "+" && (typeof a === "string" || typeof b === "string")) {
        return textLimit(string(a, ctx) + string(b, ctx), ctx);
      }
      if (["<", ">", "<=", ">="].includes(op)) {
        const left = typeof a === "string" && typeof b === "string" ? a : number(a);
        const right = typeof a === "string" && typeof b === "string" ? b : number(b);
        if (op === "<") return left < right;
        if (op === ">") return left > right;
        if (op === "<=") return left <= right;
        return left >= right;
      }
      const left = number(a), right = number(b);
      if (op === "+") return finite(left + right);
      if (op === "-") return finite(left - right);
      if (op === "*") return finite(left * right);
      if (op === "/") return finite(left / right);
      if (op === "%") return finite(left % right);
      fail("未知运算符");
    }
    function evaluate(ast, env, ctx) {
      step(ctx);
      switch (ast.kind) {
        case "literal": return ast.value;
        case "identifier": return env.get(ast.name);
        case "arrow": return cap("closure", { ast, env });
        case "array": return Object.freeze(ast.items.map((item) => data(evaluate(item, env, ctx), ctx)));
        case "object": {
          const result = {};
          for (const field of ast.fields) result[safeKey(field.name)] = data(evaluate(field.value, env, ctx), ctx);
          return Object.freeze(result);
        }
        case "member": return member(evaluate(ast.object, env, ctx), evaluate(ast.key, env, ctx), ctx);
        case "call": {
          const fn = evaluate(ast.callee, env, ctx);
          const args = ast.args.map((arg) => evaluate(arg, env, ctx));
          return invoke(fn, args, ctx);
        }
        case "unary": {
          const value = evaluate(ast.value, env, ctx);
          if (ast.op === "!") return !truth(value);
          return ast.op === "+" ? number(value) : finite(-number(value));
        }
        case "binary": {
          const left = evaluate(ast.left, env, ctx);
          if (ast.op === "&&") return truth(left) ? evaluate(ast.right, env, ctx) : left;
          if (ast.op === "||") return truth(left) ? left : evaluate(ast.right, env, ctx);
          return binary(ast.op, left, evaluate(ast.right, env, ctx), ctx);
        }
        case "conditional": return evaluate(truth(evaluate(ast.test, env, ctx)) ? ast.yes : ast.no, env, ctx);
        default: fail("未知 AST 表达式");
      }
    }
    function globals() {
      const env = new Env();
      const issue = cap("issue");
      env.set("GenUI", cap("namespace", { members: { issueNewTurn: issue } }));
      env.set("DIL", cap("namespace", { members: { useState: cap("hook"), issueNewTurn: issue } }));
      env.set("issueNewTurn", issue);
      const members = {};
      for (const name of ["min", "max", "round", "floor", "ceil", "abs"]) members[name] = cap("math", { name });
      env.set("Math", cap("namespace", { members }));
      env.set("Number", cap("number"));
      env.set("String", cap("string"));
      return env;
    }
    function render(children, env, ctx) {
      const result = [];
      function emit(node) {
        if (++ctx.outputNodes > LIMITS.nodes) fail("输出节点预算耗尽");
        result.push(node);
      }
      function append(value, literal, depth = 0) {
        step(ctx);
        if (depth > LIMITS.depth) fail("输出深度预算耗尽");
        ordinary(value);
        if (value === null || typeof value === "boolean") return;
        if (Array.isArray(value)) { value.forEach((item) => append(item, literal, depth + 1)); return; }
        if (typeof value !== "string" && typeof value !== "number") fail("节点内容只允许文本 / 数字 / 文本数组");
        emit({ type: "text", value: string(value, ctx), ...(literal ? { literal: true } : {}) });
      }
      for (const child of children) {
        step(ctx);
        if (child.kind === "text") append(child.value, false);
        else if (child.kind === "interpolation") append(evaluate(child.value, env, ctx), true);
        else {
          checkTag(child.tag);
          const props = {};
          for (const attr of child.attrs) {
            checkAttr(child.tag, attr.name);
            if (own(props, attr.name)) fail("重复属性");
            const value = evaluate(attr.value, env, ctx);
            if (attr.name === "onChange" || attr.name === "onClick") {
              const handler = info(value);
              if (!handler || !["closure", "setter"].includes(handler.kind)) fail("事件需要内部 handler");
              props[attr.name] = value;
            } else if (child.tag === "Chart" && attr.name === "content") props[attr.name] = data(value, ctx);
            else props[attr.name] = data(scalar(value), ctx);
          }
          emit({ type: "element", tag: child.tag, props, children: render(child.children, env, ctx) });
        }
      }
      return result;
    }
    function view() {
      if (busy) fail("禁止重入");
      busy = true;
      const ctx = context("view");
      try {
        const env = new Env(globals());
        let slot = 0;
        for (const declaration of program.body) {
          step(ctx);
          if (declaration.kind === "hook") {
            if (!initialized) ctx.staged[slot] = data(evaluate(declaration.init, env, ctx), ctx);
            env.set(declaration.value, ctx.staged[slot]);
            env.set(declaration.setter, cap("setter", { slot }));
            slot++;
          } else env.set(declaration.name, evaluate(declaration.value, env, ctx));
        }
        const result = render(program.children, env, ctx);
        slots = ctx.staged;
        initialized = true;
        return result;
      } finally { busy = false; }
    }
    function dispatch(handler, args = [], event = {}) {
      if (busy || notifying) fail("禁止重入");
      const meta = info(handler);
      if (!meta || !["closure", "setter"].includes(meta.kind)) fail("不是本 runtime 的事件 handler");
      const ctx = context("event", event.trusted === true);
      const safeArgs = data(args, ctx);
      if (!Array.isArray(safeArgs) || safeArgs.length > LIMITS.fields) fail("事件参数必须为有限数组");
      const previous = slots;
      busy = true;
      let changed = false;
      try {
        invoke(handler, safeArgs, ctx);
        changed = ctx.staged.some((value, i) => !Object.is(value, slots[i]));
        slots = ctx.staged;
      } finally { busy = false; }
      // 通知中允许 view() 同步重绘，但不允许嵌套派发事件。
      if (changed && onUpdate) {
        notifying = true;
        try { onUpdate(); }
        catch (error) { slots = previous; throw error; }
        finally { notifying = false; }
      }
      // 所有解释与更新均成功后，才提交唯一的外部消息意图。
      if (ctx.message !== null) {
        busy = true;
        try { issueNewTurn(ctx.message); }
        finally { busy = false; }
      }
      return null;
    }
    return Object.freeze({ view, dispatch });
  }

  const API = Object.freeze({ create, limits: LIMITS });
  if (typeof module !== "undefined" && module.exports) module.exports = API;
  if (typeof globalThis !== "undefined") globalThis.NyaGenUILanguage = API;
})();
