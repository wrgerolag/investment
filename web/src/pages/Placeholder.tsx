import { Link } from "react-router-dom";
import { EmptyState } from "../components/States";

interface Props {
  title: string;
  note?: string;
}

/** 404：地址不存在或书签失效。新鲜度横幅由 AppShell 统一注入，这里无需重复渲染。 */
export function Placeholder({ title, note }: Props) {
  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">{title}</h1>
          <p className="page-desc">地址不存在或书签已失效 · 新前端 17 个页面与对应 JSON 接口均已接入</p>
        </div>
      </div>
      <div className="card">
        <EmptyState
          title="这个地址没有对应页面"
          desc={
            note ??
            "请从左侧导航进入总览、持仓、交易计划、选股 / 选基、消息面等页面。"
          }
          action={
            <Link className="btn secondary sm" to="/">返回总览</Link>
          }
        />
      </div>
    </>
  );
}
