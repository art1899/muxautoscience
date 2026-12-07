// The one module the browser demonstration loads for its "your own API key" way to Claude:
// the official Anthropic TypeScript SDK, unchanged, with nothing added.  bridge.js imports it
// only when that way is first needed (see ../page/bridge.js, "Claude with your own API key").
export {
  default,
  AnthropicError,
  APIError,
  APIConnectionError,
  APIUserAbortError,
  AuthenticationError,
  BadRequestError,
  ContentTooLargeError,
  NotFoundError,
  PaymentRequiredError,
  PermissionDeniedError,
  RateLimitError,
} from "@anthropic-ai/sdk";
