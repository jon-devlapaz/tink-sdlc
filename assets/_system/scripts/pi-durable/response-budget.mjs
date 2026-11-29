// Both workers add the count to the outgoing request only. The session stays unchanged.
export async function showBudget(messages, cap, used) {
  const remaining = cap - used;
  if (remaining <= 0) {
    // The session has reached the cap. Keep this process available to the launcher's
    // watcher so it can stop its group and capture unfinished edits before another request.
    await new Promise(() => setInterval(() => {}, 60_000));
  }
  return { messages: [...messages, {
    role: 'system', timestamp: Date.now(),
    content: `Build response budget: ${remaining} of ${cap} responses remain, including this response.`,
  }] };
}

export default function responseBudget(pi) {
  const cap = Number(process.env.TINK_SDLC_STEP_RESPONSE_CAP);
  pi.on('context', (event, ctx) => {
    const used = ctx.sessionManager.getEntries().filter(
      (entry) => entry.type === 'message' && entry.message.role === 'assistant',
    ).length;
    return showBudget(event.messages, cap, used);
  });
}
