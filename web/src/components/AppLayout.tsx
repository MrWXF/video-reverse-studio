import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";

import { fetchHealth } from "../api/endpoints";
import { useApiQuery } from "../hooks/useApiQuery";
import { useUiStore } from "../store/uiStore";
import { Icon, type IconName } from "./Icon";
import { ModelSettingsDialog } from "./ModelSettingsDialog";
import { Toast } from "./Toast";

const MODES: Array<{ to: string; label: string; icon: IconName }> = [
  { to: "/reverse", label: "工作台", icon: "film" },
  { to: "/generate", label: "提示词", icon: "sparkles" },
  { to: "/quality", label: "质量", icon: "chart" },
];

function ModeLabel({ mode, loading, insecure }: { mode?: string; loading: boolean; insecure: boolean }) {
  if (loading) {
    return { text: "连接中", tone: "pending", detail: "正在读取服务状态" };
  }
  if (insecure) {
    return { text: "本地开发模式", tone: "warning", detail: "认证已关闭，请勿暴露到公网" };
  }
  if (mode === "mock") {
    return { text: "Mock 演示模式", tone: "warning", detail: "当前结果用于流程验证" };
  }
  if (mode === "degraded") {
    return { text: "降级运行", tone: "warning", detail: "部分能力正在使用备用方案" };
  }
  return { text: "服务在线", tone: "online", detail: "真实模型分析已启用" };
}

function crumbFor(pathname: string): string {
  if (pathname.startsWith("/generate")) {
    return "提示词工作台";
  }
  if (pathname.startsWith("/quality")) {
    return "质量观测";
  }
  if (/^\/reverse\/.+/.test(pathname)) {
    return "项目详情";
  }
  return "工作台";
}

/** 侧栏展开状态持久化键：localStorage 里存 "0" 表示收起，其余（含首次访问）默认展开。 */
const RAIL_OPEN_KEY = "rr-rail-open";

export function AppLayout() {
  // 左侧菜单栏可展开（显示中文说明）/收起（仅图标），选择记忆在 localStorage。
  const [railOpen, setRailOpen] = useState(() => {
    try {
      return localStorage.getItem(RAIL_OPEN_KEY) !== "0";
    } catch {
      return true;
    }
  });
  useEffect(() => {
    try {
      localStorage.setItem(RAIL_OPEN_KEY, railOpen ? "1" : "0");
    } catch {
      /* localStorage 不可用（隐私模式等）时静默跳过，仅本次会话生效 */
    }
  }, [railOpen]);

  const health = useApiQuery((signal) => fetchHealth(signal), []);
  const openModelSettings = useUiStore((state) => state.openModelSettings);
  const navigate = useNavigate();
  const location = useLocation();
  const status = ModeLabel({
    mode: health.data?.analysis_mode,
    loading: !health.data && !health.error,
    insecure: health.data?.insecure_no_auth ?? false,
  });
  const activeJobs = health.data ? Object.values(health.data.active_jobs_by_kind).reduce((sum, value) => sum + value, 0) : 0;

  const startAnalysis = () => {
    if (location.pathname !== "/reverse") {
      navigate("/reverse");
    }
    window.setTimeout(() => {
      document.getElementById("create")?.scrollIntoView({ behavior: "smooth", block: "start" });
      document.getElementById("upload-video-input")?.focus();
    }, 180);
  };

  return (
    <>
      <a className="skip-link" href="#react-main">
        跳到主要内容
      </a>
      <div className="rr-app">
        <nav className={`rr-rail${railOpen ? " is-open" : ""}`} aria-label="主导航">
          <NavLink className="rr-rail-logo" to="/reverse" aria-label="ReelReverse 首页">
            <Icon name="film" size={20} />
          </NavLink>

          <div className="rr-rail-links">
            {MODES.map((mode) => (
              <NavLink
                key={mode.to}
                to={mode.to}
                className={({ isActive }) => `rr-rail-link${isActive ? " is-active" : ""}`}
                title={mode.label}
                aria-label={mode.label}
              >
                <Icon name={mode.icon} size={20} />
                <span className="rr-rail-label">{mode.label}</span>
              </NavLink>
            ))}
            <a className="rr-rail-link" href="/docs" target="_blank" rel="noreferrer" title="API 文档" aria-label="打开 API 文档">
              <Icon name="external" size={18} />
              <span className="rr-rail-label">API 文档</span>
            </a>
          </div>

          <span className="rr-rail-spacer" />

          <button
            className="rr-rail-toggle"
            type="button"
            onClick={() => setRailOpen((open) => !open)}
            aria-expanded={railOpen}
            title={railOpen ? "收起菜单" : "展开菜单"}
            aria-label={railOpen ? "收起菜单" : "展开菜单"}
          >
            <Icon name={railOpen ? "arrow-left" : "arrow-right"} size={16} />
            <span className="rr-rail-label">{railOpen ? "收起菜单" : "展开菜单"}</span>
          </button>

          <span className="rr-avatar" title="本地工作区" aria-label="本地工作区">LR</span>
        </nav>

        <div className="rr-wrap">
          <header className="rr-topbar">
            <span className="rr-crumb">{crumbFor(location.pathname)}</span>
            <button
              className={`rr-status-pill is-${status.tone} is-clickable`}
              type="button"
              title={`${status.detail} · 点击查看模型配置`}
              aria-live="polite"
              onClick={openModelSettings}
            >
              <i aria-hidden="true" />
              {status.text}
            </button>
            <span className="rr-topbar-spacer" />
            <button className="rr-btn rr-btn-primary rr-topbar-cta" type="button" onClick={startAnalysis}>
              <Icon name="plus" size={15} /> 新建分析
            </button>
          </header>

          <main id="react-main" className="rr-main">
            <Outlet />
          </main>

          <footer className="rr-footer">
            <span>ReelReverse · 把参考片变成可复用的创作配方</span>
            <span className="rr-footer-status"><i className={`rr-status-dot is-${status.tone}`} aria-hidden="true" />{status.text}{activeJobs ? ` · ${activeJobs} 个任务运行中` : ""}</span>
          </footer>
        </div>

        <nav className="rr-mobile-nav" aria-label="移动端导航">
          {MODES.map((mode) => (
            <NavLink key={mode.to} to={mode.to} className={({ isActive }) => `rr-mobile-nav-link${isActive ? " is-active" : ""}`}>
              <Icon name={mode.icon} size={20} />
              <span>{mode.label}</span>
            </NavLink>
          ))}
          <button className="rr-mobile-nav-link rr-mobile-create" type="button" onClick={startAnalysis}>
            <Icon name="plus" size={21} />
            <span>新建</span>
          </button>
        </nav>
      </div>
      <ModelSettingsDialog />
      <Toast />
    </>
  );
}
