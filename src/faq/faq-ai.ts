import type { FaqAi, FaqModel, FaqRunOutput } from "./faq-route";

/**
 * The "Ask anything" model backend. When an agentprofile token is configured
 * (the Worker secret AGENTPROFILE_TOKEN, a dedicated agent token with the
 * llm:invoke scope), questions are answered by auto-quick through the
 * agentprofile LLM front door — OpenAI-compatible, and its streamed chunks are
 * the `choices[0].delta.content` shape the route's parser already accepts.
 * Without a token the Workers AI binding answers with llama, exactly as
 * before; and if the front door refuses a call (HTTP error, no body), that
 * call falls back to the binding rather than failing the visitor's question.
 *
 * auto-quick (Gemini Flash-Lite via the front door; measured 200 in 1.5 s,
 * 2026-12-23) replaced gpt-6.2-astra, whose Azure lane returned 401 on every
 * ask after Azure retirement. The request keeps the front door's measured
 * parameter contract: `max_completion_tokens`, no temperature.
 */
export const FRONT_DOOR_MODEL: FaqModel = "auto-quick";

export const FRONT_DOOR_URL =
	"https://profile.barkleesanders.com/llm/v1/chat/completions";

const FALLBACK_MODEL: FaqModel = "@cf/meta/llama-3.3-70b-instruct-fp8-fast";

export function agentProfileBackend(env: {
	AGENTPROFILE_TOKEN?: string;
	AI: FaqAi;
}): { ai: FaqAi; model: FaqModel } | undefined {
	const token = env.AGENTPROFILE_TOKEN;

	if (!token) return undefined;
	const fallback = env.AI;
	const ai: FaqAi = {
		async run(_model, input): Promise<FaqRunOutput> {
			try {
				const res = await fetch(FRONT_DOOR_URL, {
					method: "POST",
					headers: {
						authorization: `Bearer ${token}`,
						"content-type": "application/json",
					},
					body: JSON.stringify({
						model: FRONT_DOOR_MODEL,
						messages: input.messages,
						max_completion_tokens: input.max_tokens,
						stream: true,
					}),
				});

				if (!res.ok || !res.body)
					throw new Error(
						`agentprofile front door: HTTP ${res.status}`,
					);

				return res.body;
			} catch (err) {
				console.error(
					JSON.stringify({
						msg: "faq.ai.fallback",
						error: err instanceof Error ? err.message : String(err),
					}),
				);

				return fallback.run(FALLBACK_MODEL, input);
			}
		},
	};

	return { ai, model: FRONT_DOOR_MODEL };
}
