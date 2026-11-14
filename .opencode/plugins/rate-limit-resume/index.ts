
import { Plugin } from "@opencode/plugin"

const DELAY_MS = 5 * 60 * 1000
const MAX_RESUMES = 12

const RESUME_PROMPT =
  "上一次执行因 API 429 限流而中断。请继续此前未完成的任务，" +
  "先检查当前进度和工作区状态，避免重复执行已完成的操作。"

export default Plugin.define({
  id: "rate-limit-resume",

  setup(ctx) {
    const controller = new AbortController()
    const timers = new Map<
      string,
      ReturnType<typeof setTimeout>
    >()
    const attempts = new Map<string, number>()

    function cancel(sessionID: string) {
      const timer = timers.get(sessionID)
      if (timer) clearTimeout(timer)

      timers.delete(sessionID)
      attempts.delete(sessionID)
    }

    function isRateLimited(error: unknown): boolean {
      if (!error || typeof error !== "object") {
        return false
      }

      const e = error as {
        type?: string
        status?: number
        message?: string
      }

      return (
        e.status === 429 ||
        e.type === "provider.rate-limit" ||
        /\b429\b/.test(e.message ?? "")
      )
    }

    function schedule(sessionID: string) {
      if (timers.has(sessionID)) return

      const count = attempts.get(sessionID) ?? 0
      if (count >= MAX_RESUMES) {
        console.warn(
          `[auto-resume] Reached limit: ${sessionID}`
        )
        return
      }

      attempts.set(sessionID, count + 1)

      const timer = setTimeout(() => {
        timers.delete(sessionID)

        void ctx.session.prompt({
          sessionID,
          text: RESUME_PROMPT,
        }).catch((error) => {
          console.error("[auto-resume] Failed:", error)
        })
      }, DELAY_MS)

      timers.set(sessionID, timer)
    }

    void (async () => {
      try {
        const events = ctx.event.subscribe({
          signal: controller.signal,
          types: [
            "session.execution.failed",
            "session.execution.succeeded",
            "session.execution.interrupted",
            "session.execution.started",
            "session.inbox.enqueued",
            "session.deleted",
          ],
        })

        for await (const event of events) {
          const sessionID = event.data.sessionID
          if (!sessionID) continue

          if (event.type === "session.execution.failed") {
            if (isRateLimited(event.data.error)) {
              schedule(sessionID)
            } else {
              cancel(sessionID)
            }
            continue
          }

          if (
            event.type === "session.execution.succeeded" ||
            event.type === "session.execution.interrupted" ||
            event.type === "session.deleted"
          ) {
            cancel(sessionID)
            continue
          }

          // 用户手动发消息或启动执行时取消待触发任务
          if (timers.has(sessionID)) {
            cancel(sessionID)
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          console.error("[auto-resume]", error)
        }
      }
    })()

    return () => {
      controller.abort()
      for (const timer of timers.values()) {
        clearTimeout(timer)
      }
      timers.clear()
    }
  },
})
