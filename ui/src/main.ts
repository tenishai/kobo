import { mount } from "svelte";
import "./app.css";
import "./lib/shadcn.css";
import App from "./App.svelte";
import { installSignInRedirect } from "./lib/signIn";

installSignInRedirect();

const target = document.getElementById("app");
if (!target) {
  throw new Error("missing #app mount element");
}

const app = mount(App, { target });

export default app;
