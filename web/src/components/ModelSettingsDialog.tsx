import { useEffect } from "react";

import { fetchModelSettings } from "../api/endpoints";
import type { ModelSettings } from "../api/types";
import { useApiQuery } from "../hooks/useApiQuery";
import { useUiStore } from "../store/uiStore";
import { Icon } from "./Icon";

function StatusRow({
  label,
  detail,
  enabled,
}: {
  label: string;
  detail: string;
  enabled: boolean;
}) {
  return (
    <div className="rr-model-status-row">
      <div>
        <strong>{label}</strong>
        <span>{detail}</span>
      </div>
      <span className={`rr-model-badge${enabled ? " is-on" : ""}`}>
        <i aria-hidden="true" />
        {enabled ? "已启用" : "未配置"}
      </span>
    </div>
  );
}

/** 模型配置面板：展示当前模式、给出 .env 接入指引，可从任意 Mock 横幅打开。 */
export function ModelSettingsDialog() {
  const open = useUiStore((state) => state.modelSettingsOpen);
  const close = useUiStore((state) => state.closeModelSettings);
  const query = useApiQuery((signal) => fetchModelSettings(signal), []);
  // 面板打开时才拉取，避免每次页面加载都请求
  useEffect(() => {
    if (open) {
      query.refresh();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        close();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, close]);

  if (!open) {
    return null;
  }
  const data: ModelSettings | null = query.data;

  return (
    <div
      className="rr-dialog-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="模型配置"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          close();
        }
      }}
    >
      <div className="rr-dialog rr-model-dialog">
        <header className="rr-dialog-head">
          <div>
            <p className="rr-eyebrow">MODEL SETTINGS</p>
            <h2>模型与 API 配置</h2>
          </div>
          <button className="rr-icon-btn" type="button" onClick={close} aria-label="关闭配置面板">
            <Icon name="more" size={18} />
          </button>
        </header>

        {query.error ? (
          <div className="rr-inline-empty is-error">
            <Icon name="alert" size={20} />
            <strong>配置状态读取失败</strong>
            <p>{query.error}</p>
          </div>
        ) : !data ? (
          <div className="rr-inline-empty">
            <Icon name="refresh" size={20} className="is-spinning" />
            <p>正在读取服务端配置…</p>
          </div>
        ) : (
          <>
            {data.analysis_mode === "mock" ? (
              <div className="rr-dialog-notice">
                <Icon name="alert" size={17} />
                <div>
                  <strong>当前为 Mock 演示模式</strong>
                  <span>
                    分析与提示词由本地规则生成，仅用于验证流程。按下方指引配置
                    .env 并重启服务后，即可切换到真实模型；已分析的项目可直接点「重新分析」，无需删除重传。
                  </span>
                </div>
              </div>
            ) : (
              <div className="rr-dialog-notice is-ok">
                <Icon name="check" size={17} />
                <div>
                  <strong>真实模型已启用</strong>
                  <span>分析与提示词由所配置的模型生成。</span>
                </div>
              </div>
            )}

            <section className="rr-model-section" aria-label="当前配置状态">
              <h3>当前状态</h3>
              <StatusRow
                label="文本 / 视觉模型"
                detail={`${data.llm.provider} · ${data.llm.model}${data.llm.vision_model ? ` · 视觉 ${data.llm.vision_model}` : ""}`}
                enabled={data.llm.enabled}
              />
              <StatusRow
                label="语音转写（台词）"
                detail={data.asr.provider === "none" ? "未启用" : `${data.asr.provider} · ${data.asr.model}`}
                enabled={data.asr.enabled}
              />
              <StatusRow
                label="视频生成"
                detail={
                  data.video_generation.mode === "mock"
                    ? "Mock 本地占位（ffmpeg 渲染，验证链路用）"
                    : `${data.video_generation.label} · ${data.video_generation.model}`
                }
                enabled={data.video_generation.mode !== "unavailable"}
              />
              <StatusRow
                label="费用单价"
                detail={data.pricing.configured ? `已配置（${data.pricing.currency}）` : "未配置，只展示 token 不估算金额"}
                enabled={data.pricing.configured}
              />
            </section>

            <section className="rr-model-section" aria-label="配置指引">
              <h3>如何接入真实模型</h3>
              <p className="rr-model-hint">
                配置文件：<code>{data.setup.env_file}</code>
                （密钥只保存在服务端，前端永不回传）。逐项填好后重启服务生效。
              </p>
              {data.setup.steps.map((step) => (
                <details className="rr-model-step" key={step.goal} open={step.goal.includes("文本")}>
                  <summary>{step.goal}</summary>
                  <table className="rr-model-vars">
                    <thead>
                      <tr><th>环境变量</th><th>示例值</th><th>说明</th></tr>
                    </thead>
                    <tbody>
                      {step.vars.map((item) => (
                        <tr key={item.name}>
                          <td><code>{item.name}</code></td>
                          <td><code>{item.example}</code></td>
                          <td>{item.note}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </details>
              ))}
              <p className="rr-model-hint">
                完整说明见仓库内 <code>docs/model-setup.md</code>；配置示例见 <code>.env.example</code>。
              </p>
            </section>
          </>
        )}
      </div>
    </div>
  );
}
