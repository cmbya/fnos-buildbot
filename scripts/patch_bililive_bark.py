"""Add Bark notification support to the fixed biliLive-tools source checkout."""

from pathlib import Path


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    if text.count(old) != 1:
        raise RuntimeError(f"Bark patch anchor changed: {path}: {old[:100]!r}")
    path.write_text(text.replace(old, new))


def patch(source: Path) -> None:
    types = source / "packages/types/src/index.ts"
    replace_once(
        types,
        "export interface NotificationNtfyConfig {\n  url: string;\n  topic: string;\n}\n",
        "export interface NotificationNtfyConfig {\n  url: string;\n  topic: string;\n}\n\n/** Bark 推送配置 */\nexport interface NotificationBarkConfig {\n  /** Bark 推送地址，例如 https://api.day.app/your-key */\n  url: string;\n  /** 中断级别 */\n  level?: \"active\" | \"timeSensitive\" | \"passive\";\n  /** Bark 声音名称，可留空 */\n  sound?: string;\n}\n",
    )
    replace_once(
        types,
        'type?: "server" | "mail" | "tg" | "system" | "ntfy" | "allInOne" | "customHttp" | null;',
        'type?: "server" | "mail" | "tg" | "system" | "ntfy" | "bark" | "allInOne" | "customHttp" | null;',
    )
    replace_once(
        types,
        "      ntfy: NotificationNtfyConfig;\n      allInOne: NotificationPushAllInAllConfig;",
        "      ntfy: NotificationNtfyConfig;\n      bark: NotificationBarkConfig;\n      allInOne: NotificationPushAllInAllConfig;",
    )

    enum = source / "packages/shared/src/enum.ts"
    replace_once(enum, '  ntfy = "ntfy",\n', '  ntfy = "ntfy",\n  bark = "bark",\n')
    replace_once(
        enum,
        '      ntfy: {\n        url: "",\n        topic: "",\n      },\n',
        '      ntfy: {\n        url: "",\n        topic: "",\n      },\n      bark: {\n        url: "",\n        level: "active",\n        sound: "",\n      },\n',
    )

    notify = source / "packages/shared/src/notify.ts"
    replace_once(
        notify,
        "  NotificationNtfyConfig,\n",
        "  NotificationNtfyConfig,\n  NotificationBarkConfig,\n",
    )
    replace_once(
        notify,
        "/**\n * allInOne发送通知\n */\n",
        '''/** 通过 Bark 发送通知 */
export async function sendByBark(title: string, desp: string, options: NotificationBarkConfig) {
  if (!options?.url) {
    throw new Error("Bark推送地址不能为空");
  }
  const data = {
    title,
    body: desp,
    level: options.level || "active",
    sound: options.sound || undefined,
  };
  const res = await fetch(options.url, {
    method: "POST",
    body: JSON.stringify(data),
    headers: { "Content-Type": "application/json" },
  });
  if (!res.ok) {
    throw new Error(`Bark HTTP ${res.status}`);
  }
  const result = await res.json().catch(() => ({}));
  if (result && typeof result.code === "number" && result.code !== 200) {
    throw new Error(result.message || `Bark code ${result.code}`);
  }
  log.info("sendByBark res", result);
}

/**
 * allInOne发送通知
 */
''',
    )
    replace_once(
        notify,
        '    case "allInOne":\n',
        '    case "bark":\n      await sendByBark(title, desp, appConfig?.notification?.setting?.bark);\n      break;\n    case "allInOne":\n',
    )

    ui = source / "packages/app/src/renderer/src/pages/setting/NotificationSetting.vue"
    replace_once(
        ui,
        '    <template v-else-if="config.notification.setting.type === NotificationType.allInOne">\n',
        '''    <template v-else-if="config.notification.setting.type === NotificationType.bark">
      <n-form-item>
        <template #label>
          <Tip
            tip="填写完整 Bark 推送地址，例如 https://api.day.app/your-key；自建 Bark 服务填写对应域名和路径"
            text="推送地址"
          ></Tip>
        </template>
        <n-input
          v-model:value="config.notification.setting.bark.url"
          placeholder="https://api.day.app/your-key"
        ></n-input>
      </n-form-item>
      <n-form-item label="中断级别">
        <n-select
          v-model:value="config.notification.setting.bark.level"
          :options="[
            { value: 'active', label: '主动（响铃）' },
            { value: 'timeSensitive', label: '时效性通知' },
            { value: 'passive', label: '被动（不响铃）' },
          ]"
          style="width: 220px"
        />
      </n-form-item>
      <n-form-item label="声音">
        <n-input
          v-model:value="config.notification.setting.bark.sound"
          placeholder="留空使用 Bark 默认声音，例如 alarm"
        ></n-input>
      </n-form-item>
    </template>
    <template v-else-if="config.notification.setting.type === NotificationType.allInOne">
''',
    )
    replace_once(
        ui,
        '  { value: NotificationType.ntfy, label: "ntfy" },\n',
        '  { value: NotificationType.ntfy, label: "ntfy" },\n  { value: NotificationType.bark, label: "Bark" },\n',
    )

