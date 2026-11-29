<script setup lang="ts">
import { computed, ref, watch } from "vue";

import { getModelConfigSourceLabel, getModelConfigStateLabel } from "@/lib/report";
import type { HealthData, ModelConfigStatus, ModelConfigUpdatePayload } from "@/types/api";

const OFFICIAL_ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3";
const DEFAULT_MODEL_NAME = "doubao-seed-2-0-pro-260215";

const props = defineProps<{
  open: boolean;
  modelConfig: ModelConfigStatus | null;
  health: HealthData | null;
  saving: boolean;
  deleting: boolean;
  feedback: {
    tone: "success" | "warn" | "error";
    message: string;
  } | null;
}>();

const emit = defineEmits<{
  (event: "close"): void;
  (event: "configure", payload: ModelConfigUpdatePayload): void;
  (event: "delete-config"): void;
}>();

const arkBaseUrl = ref(OFFICIAL_ARK_BASE_URL);
const modelName = ref(DEFAULT_MODEL_NAME);
// Ephemeral local draft ONLY; never written to localStorage, URL, or workspace form.
const apiKeyInput = ref("");

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      arkBaseUrl.value = (props.modelConfig?.ark_base_url || props.health?.ark_base_url || OFFICIAL_ARK_BASE_URL).trim();
      modelName.value = (props.modelConfig?.model_name || props.health?.model_name || DEFAULT_MODEL_NAME).trim();
    } else {
      apiKeyInput.value = "";
    }
  },
  { immediate: true },
);

const isEnvManaged = computed(() => (props.modelConfig?.config_mode ?? props.health?.config_mode) === "env");
const isServerReady = computed(() => (props.modelConfig ? props.modelConfig.llm_ready : Boolean(props.health?.llm_ready)));
const serverStatusLabel = computed(() => getModelConfigStateLabel(props.modelConfig, props.health));
const configSourceLabel = computed(() => getModelConfigSourceLabel(props.modelConfig, props.health));

const serverStatusTone = computed(() => {
  if (isEnvManaged.value) {
    return isServerReady.value ? "good" : "warn";
  }
  return isServerReady.value ? "good" : "neutral";
});

const inputStatusLabel = computed(() => {
  if (isEnvManaged.value) {
    return "由部署环境管理";
  }
  if (props.saving) {
    return "验证中...";
  }
  if (apiKeyInput.value.trim().length > 0) {
    return "已填写（待验证）";
  }
  if (isServerReady.value) {
    return "已验证可用（输入框已清空）";
  }
  return "未填写";
});

const inputStatusTone = computed(() => {
  if (props.saving || apiKeyInput.value.trim().length > 0) {
    return "warn";
  }
  if (isServerReady.value) {
    return "good";
  }
  return "neutral";
});

const busy = computed(() => props.saving || props.deleting);
const canConfigure = computed(
  () =>
    !isEnvManaged.value &&
    !busy.value &&
    apiKeyInput.value.trim().length > 0 &&
    arkBaseUrl.value.trim().length > 0 &&
    modelName.value.trim().length > 0,
);
const canDelete = computed(() => !isEnvManaged.value && !busy.value);

const keyPlaceholder = computed(() => {
  if (isEnvManaged.value) {
    return "当前由部署环境管理，不在浏览器录入密钥";
  }
  if (isServerReady.value) {
    return "已有可用配置（不回显密钥）；输入新密钥可验证并替换";
  }
  return "输入火山方舟 Ark API Key";
});

function clearSecretDraft(): void {
  apiKeyInput.value = "";
}

defineExpose({
  clearSecretDraft,
});

function handleConfigure(): void {
  if (!canConfigure.value) {
    return;
  }
  emit("configure", {
    api_key: apiKeyInput.value.trim(),
    ark_base_url: arkBaseUrl.value.trim(),
    model_name: modelName.value.trim(),
  });
}

function handleDelete(): void {
  if (!canDelete.value) {
    return;
  }
  apiKeyInput.value = "";
  emit("delete-config");
}

function handleClose(): void {
  if (busy.value) {
    return;
  }
  apiKeyInput.value = "";
  emit("close");
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-overlay" @click.self="handleClose">
      <section
        class="surface-card model-config-modal fade-in"
        role="dialog"
        aria-modal="true"
        aria-labelledby="model-config-modal-title"
      >
        <header class="model-config-modal__header">
          <div>
            <p class="eyebrow">Ark Runtime Credential</p>
            <h2 id="model-config-modal-title">模型 API 配置</h2>
          </div>
          <button class="secondary-button model-config-modal__close" type="button" :disabled="busy" @click="handleClose">
            关闭
          </button>
        </header>

        <div class="model-config-runtime-banner" role="note">
          <strong>密钥仅本次服务运行有效</strong>
          <p>
            界面录入的密钥仅保存在后端当前进程内存中，不会写入
            <code>.env</code>、SQLite、浏览器本地存储或日志；已配置的密钥不会回显。重启后端或点击“一键删除”后需重新配置。
          </p>
        </div>

        <dl class="model-config-status-strip">
          <div>
            <dt>当前服务状态</dt>
            <dd>
              <span class="status-pill" :class="`status-pill--${serverStatusTone}`">{{ serverStatusLabel }}</span>
            </dd>
          </div>
          <div>
            <dt>密钥录入状态</dt>
            <dd>
              <span class="status-pill" :class="`status-pill--${inputStatusTone}`">{{ inputStatusLabel }}</span>
            </dd>
          </div>
          <div>
            <dt>当前模型</dt>
            <dd>{{ modelConfig?.model_name || health?.model_name || DEFAULT_MODEL_NAME }}</dd>
          </div>
          <div>
            <dt>配置来源</dt>
            <dd>{{ configSourceLabel }}</dd>
          </div>
        </dl>

        <div v-if="isEnvManaged" class="notice-banner notice-banner--info">
          当前后端启用了显式环境变量模式（<code>LLM_CONFIG_MODE=env</code>），凭据<strong>由部署环境管理</strong>。为保护部署文件安全，界面不会修改或删除
          <code>.env</code> 与系统环境变量。
        </div>

        <p
          v-if="feedback"
          class="notice-banner"
          :class="{
            'notice-banner--success': feedback.tone === 'success',
            'notice-banner--info': feedback.tone === 'warn',
            'notice-banner--error': feedback.tone === 'error',
          }"
        >
          {{ feedback.message }}
        </p>

        <form class="model-config-form" autocomplete="off" @submit.prevent="handleConfigure">
          <label class="form-field">
            <span>Ark 服务端点</span>
            <input
              v-model="arkBaseUrl"
              type="url"
              name="ark_base_url"
              autocomplete="off"
              :disabled="busy || isEnvManaged"
              placeholder="https://ark.cn-beijing.volces.com/api/v3"
            />
          </label>

          <label class="form-field">
            <span>模型名称</span>
            <input
              v-model="modelName"
              type="text"
              name="model_name"
              autocomplete="off"
              :disabled="busy || isEnvManaged"
              placeholder="doubao-seed-2-0-pro-260215"
            />
          </label>

          <label class="form-field">
            <span>API 密钥（独立密码框，成功后自动清空）</span>
            <input
              v-model="apiKeyInput"
              type="password"
              name="ark_runtime_secret"
              autocomplete="new-password"
              spellcheck="false"
              data-lpignore="true"
              data-1p-ignore="true"
              :disabled="busy || isEnvManaged"
              :placeholder="keyPlaceholder"
            />
            <small>
              仅当点击“一键配置”并通过后端连通性校验后，状态才会切换为“已验证可用”；验证失败不会覆盖上一份可用配置。
            </small>
          </label>

          <div class="model-config-modal__actions">
            <button class="primary-button" type="submit" :disabled="!canConfigure">
              {{ saving ? "验证并配置中..." : "一键配置" }}
            </button>
            <button
              class="secondary-button secondary-button--danger"
              type="button"
              :disabled="!canDelete"
              @click="handleDelete"
            >
              {{ deleting ? "删除中..." : "一键删除" }}
            </button>
          </div>
        </form>
      </section>
    </div>
  </Teleport>
</template>
