export async function api(path, body) {
  const options = { cache: 'no-store', signal: AbortSignal.timeout(35000) };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, options);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

// 用列表快照的版本订阅下一次变化。读取会话和消息期间的来信会唤醒下一轮。
export async function followSessions(onSnapshot, onDisconnect) {
  let version;
  let retryDelay = 1000;
  while (true) {
    try {
      if (version !== undefined) {
        const poll = await api(`poll?since=${version}`);
        if (!poll.changed) continue;
      }
      const snapshot = await api('sessions');
      await onSnapshot(snapshot);
      version = snapshot.version;
      retryDelay = 1000;
    } catch {
      onDisconnect();
      version = undefined;
      await new Promise((resolve) => setTimeout(resolve, retryDelay));
      retryDelay = Math.min(retryDelay * 2, 8000);
    }
  }
}
