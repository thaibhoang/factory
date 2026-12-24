import { StrictMode } from "react"
import { createRoot } from "react-dom/client"
import { App } from "@/App"
import { createServices } from "@/lib/services"
import "@/index.css"

const services = createServices()

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App services={services} />
  </StrictMode>,
)
