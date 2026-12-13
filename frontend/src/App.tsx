import { Route, Routes, useParams } from "react-router";
import { LoginPage } from "./auth/LoginPage";
import { RequireAuth } from "./auth/RequireAuth";
import { SignupPage } from "./auth/SignupPage";
import { AppShell } from "./layout/AppShell";
import { ComingSoonPage } from "./pages/ComingSoonPage";
import { DashboardPage } from "./pages/DashboardPage";
import { OrdersPage } from "./pages/OrdersPage";
import { PortfolioPage } from "./pages/PortfolioPage";
import { StockPage } from "./pages/StockPage";
import { SystemStatusPage } from "./pages/SystemStatusPage";
import { TrackRecordPage } from "./pages/TrackRecordPage";
import { WatchlistPage } from "./pages/WatchlistPage";

function StockPageRoute() {
  const { instrumentId } = useParams();
  // Key by the route param so navigating between stocks remounts the page:
  // a fresh component instance resets `range` state and both query
  // observers, instead of reusing stale query results across instruments.
  return <StockPage key={instrumentId} />;
}

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/signup" element={<SignupPage />} />
      <Route element={<RequireAuth />}>
        <Route element={<AppShell />}>
          <Route index element={<DashboardPage />} />
          <Route path="stocks/:instrumentId" element={<StockPageRoute />} />
          <Route path="recommendations" element={<ComingSoonPage title="Recommendations" milestone="M3" />} />
          <Route path="portfolio" element={<PortfolioPage />} />
          <Route path="orders" element={<OrdersPage />} />
          <Route path="watchlist" element={<WatchlistPage />} />
          <Route path="track-record" element={<TrackRecordPage />} />
          <Route path="system" element={<SystemStatusPage />} />
        </Route>
      </Route>
    </Routes>
  );
}
