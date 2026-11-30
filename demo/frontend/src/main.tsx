import { createRoot } from "react-dom/client";
import { Playground } from "./playground";
import "./styles.css";

const root = document.getElementById("root");
if (!root) throw new Error("Missing playground root");
createRoot(root).render(<Playground />);
