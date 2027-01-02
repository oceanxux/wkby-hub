import type {ChatProxyState} from './types';

export type ChatProxyDisplayInput = ChatProxyState;

export interface ChatProxyDisplay {
  /** 开关始终编辑配置。即使上游覆盖配置，也可将配置改回与运行值一致。 */
  checked: boolean;
  usesSocks: boolean | null;
  /** 仅上游 /status 成功且回包一致时才知道运行值。 */
  runtimeUsesSocks: boolean | null;
  pending: boolean;
  showEnvOverride: boolean;
}

export function chatProxyDisplay(state: ChatProxyDisplayInput | null): ChatProxyDisplay {
  const unavailable = {checked: false, usesSocks: null, runtimeUsesSocks: null, pending: false, showEnvOverride: false};
  if (!state || state.available !== true || ('ok' in state && state.ok !== true)
      || typeof state.config_inference_direct !== 'boolean'
      || (state.effective_source !== 'upstream' && state.effective_source !== 'config')
      || typeof state.inference_direct !== 'boolean' || state.chat_uses_socks !== !state.inference_direct) {
    return unavailable;
  }
  const usesSocks = !state.config_inference_direct;
  const runtimeUsesSocks = state.effective_source === 'upstream' ? state.chat_uses_socks : null;
  const pending = state.pending_reload === true;
  return {
    checked: usesSocks, usesSocks, runtimeUsesSocks, pending,
    showEnvOverride: !pending && runtimeUsesSocks !== null && runtimeUsesSocks !== usesSocks,
  };
}

export function shouldPollChatProxy(state: ChatProxyDisplayInput | null): boolean {
  return chatProxyDisplay(state).pending;
}
