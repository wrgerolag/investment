import { Link } from "react-router-dom";
import { WorkspaceIcon } from "../components/WorkspaceIcon";

interface Props {
  title: string;
  note?: string;
}

export function Placeholder({ title, note }: Props) {
  return (
    <section className="card recovery-page">
      <span className="recovery-icon"><WorkspaceIcon name="search" size={26} /></span>
      <h1 className="page-title">{title}</h1>
      <p>{note ?? "请检查地址，或使用导航重新打开页面。"}</p>
      <Link className="btn primary" to="/">返回总览 <WorkspaceIcon name="arrow" size={15} /></Link>
    </section>
  );
}
