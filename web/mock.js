const seeds = [
  {
    id: "lin", name: "林小满", account: "工作号", avatar: "lin", detail: "山野品牌 · 内容策划",
    managed: true,
    messages: [
      { side: "in", time: "10:24", text: "早呀！山野秋季拍摄的场地，我昨天去看了，给你看看湖边这个机位。" },
      { side: "in", time: "10:25", image: "./assets/lake.jpg", imageName: "湖畔勘景.jpg", imageAlt: "秋季拍摄勘景，山林环绕的湖畔" },
      { side: "out", time: "10:36", text: "这个角度好，湖面倒影也很干净。可以先帮我们留到周五吗？" },
      { side: "in", time: "10:42", text: "可以呀，我先把周五上午给你们留着。" },
    ],
    report: {
      decision: "周五上午的湖边机位，要定下来吗？",
      reply: "看过小满发来的勘景照，已请她暂留周五上午的档期。",
      effect: "小满已留出档期，等您确认后就能约摄影师。",
    },
  },
  {
    id: "mountain", name: "山野秋季企划", account: "工作号", avatar: "mountain", group: true,
    detail: "项目群 · 6 人", unread: 2,
    messages: [
      { side: "out", time: "09:56", text: "大家早，出外景要带的东西今天一起对一下吧。" },
      { side: "in", time: "10:28", text: "阿泽：帐篷、折叠椅和小推车都在库房。" },
      { side: "in", time: "10:31", text: "阿泽：我把道具清单发群里，大家看看还缺什么。" },
    ],
  },
  {
    id: "chen", name: "陈屿", account: "工作号", avatar: "chen", detail: "澄印工作室 · 印刷",
    managed: true,
    messages: [
      { side: "in", time: "09:42", text: "样册封面想看暖白还是米色？我下午过来，可以顺路带样。" },
      { side: "out", time: "09:49", text: "两款都带一张吧，放在样册旁边比一下更准。" },
      { side: "in", time: "10:16", text: "好，下午两点带纸样过来。" },
    ],
    report: {
      decision: "下午看过纸样后，选定样册封面的颜色。",
      reply: "已请陈屿带暖白和米色两款实物纸样。",
      effect: "今天下午两点当面比色，印厂会等确认后开印。",
    },
  },
  {
    id: "coast", name: "阿澜", account: "生活号", avatar: "coast", detail: "微信好友", unread: 1,
    messages: [
      { side: "out", time: "09:32", text: "你说海边那家店，是路口有棵树的那家吗？" },
      { side: "in", time: "10:03", text: "对！周末一起去喝咖啡呀 ☕️" },
    ],
  },
  {
    id: "studio", name: "一间设计工作室", account: "工作号", avatar: "studio", group: true,
    detail: "工作群 · 4 人",
    messages: [
      { side: "out", time: "09:21", text: "这版画册我看完了，目录的页码还要挪一下。" },
      { side: "in", time: "09:48", text: "小周：新版画册已经放在共享文件夹了。" },
    ],
  },
  {
    id: "cat", name: "妈妈", account: "生活号", avatar: "cat", detail: "微信好友",
    messages: [
      { side: "in", time: "08:55", text: "小橘今天又睡在你那把椅子上了。" },
      { side: "out", time: "09:08", text: "哈哈，周末回家给它带罐头。" },
      { side: "in", time: "09:26", text: "好，回来前说一声，给你炖汤。" },
    ],
  },
  {
    id: "leaf", name: "许青禾", account: "工作号", avatar: "leaf", detail: "青禾花房 · 主理人",
    managed: true, unread: 1,
    messages: [
      { side: "in", time: "08:46", text: "今天这批芒草到了，上次说的长枝给你留几扎？" },
      { side: "out", time: "08:52", text: "先留两扎，周四布景用，谢谢青禾。" },
      { side: "in", time: "09:12", text: "帮你留好了，周四直接来拿就行。" },
    ],
    report: {
      decision: "周四谁去花房取芒草？",
      reply: "已请青禾给布景留两扎长枝芒草。",
      effect: "花材已经留好，周四可到店自提。",
    },
  },
  {
    id: "city", name: "周末散步小队", account: "生活号", avatar: "city", group: true,
    detail: "群聊 · 5 人",
    messages: [
      { side: "in", time: "08:37", text: "方方：周六走运河这段吗？早上人少。" },
      { side: "out", time: "08:44", text: "我可以，在桥西那边集合？" },
      { side: "in", time: "08:58", text: "方方：那就九点，桥西书店门口见。" },
    ],
  },
];

export const conversations = seeds.map((seed) => ({
  unread: 0,
  managed: false,
  ...seed,
  avatar: `./assets/${seed.avatar}.jpg`,
  time: seed.messages.at(-1).time,
  messages: seed.messages.map((message, index) => ({
    id: `${seed.id}-${index + 1}`,
    ...(message.side === "out" ? { status: "verified" } : {}),
    ...message,
  })),
}));

const prefix = "wechat-hub:mock:v1:";
const verificationDelay = 800;
const listeners = new Set();
const findChat = (id) => conversations.find((chat) => chat.id === id);

export function subscribe(callback) {
  listeners.add(callback);
  return () => listeners.delete(callback);
}

function notify() {
  listeners.forEach((callback) => callback());
}

// Store individual changes so sending in a second tab cannot replace another thread.
function persist(key, value) {
  try {
    localStorage.setItem(prefix + key, JSON.stringify(value));
  } catch {
    // Private browsing and full storage still support an in-memory session.
  }
}

function addMessage(chat, record) {
  if (chat.messages.some((message) => message.id === record.id)) return;
  const delay = record.sentAt + verificationDelay - Date.now();
  const message = { ...record, side: "out", status: delay > 0 ? "sending" : "verified" };
  chat.messages.push(message);
  chat.messages.sort((a, b) => (a.sentAt ?? 0) - (b.sentAt ?? 0));
  const latest = chat.messages.at(-1);
  chat.time = latest.time;
  chat.lastSentAt = latest.sentAt;
  conversations.sort((a, b) => (b.lastSentAt ?? 0) - (a.lastSentAt ?? 0));
  if (delay > 0) {
    setTimeout(() => {
      message.status = "verified";
      notify();
    }, delay);
  }
}

export function sendMessage(id, text) {
  const chat = findChat(id);
  const body = text.trim();
  if (!chat || !body) return;
  const now = new Date();
  const messageId = globalThis.crypto?.randomUUID?.() ?? `${now.getTime()}-${Math.random().toString(36).slice(2)}`;
  const message = {
    id: messageId,
    text: body,
    time: now.toTimeString().slice(0, 5),
    sentAt: now.getTime(),
  };
  persist(`${id}:message:${message.id}`, message);
  addMessage(chat, message);
  notify();
  return message.id;
}

export function setManaged(id, managed) {
  const chat = findChat(id);
  if (!chat || typeof managed !== "boolean" || chat.managed === managed) return;
  chat.managed = managed;
  persist(`${id}:managed`, managed);
  notify();
}

export function markRead(id) {
  const chat = findChat(id);
  if (!chat || !chat.unread) return;
  chat.unread = 0;
  persist(`${id}:unread`, 0);
  notify();
}

function restore(key, raw) {
  if (!key?.startsWith(prefix) || raw === null) return;
  const [id, field, messageId] = key.slice(prefix.length).split(":");
  const chat = findChat(id);
  if (!chat) return;
  let value;
  try {
    value = JSON.parse(raw);
  } catch {
    return;
  }
  if (field === "managed" && typeof value === "boolean") chat.managed = value;
  if (field === "unread" && value === 0) chat.unread = 0;
  if (field === "message" && value?.id === messageId && typeof value.text === "string"
      && typeof value.time === "string" && Number.isFinite(value.sentAt)) {
    addMessage(chat, value);
  }
}

try {
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith(prefix)) restore(key, localStorage.getItem(key));
  }
} catch {
  // The fixture data is available even if browser storage is disabled.
}

window.addEventListener("storage", (event) => {
  if (event.key?.startsWith(prefix)) {
    restore(event.key, event.newValue);
    notify();
  }
});
