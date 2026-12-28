import AppHeader from './components/AppHeader'
import HomePage from './pages/HomePage'

export default function App() {
  return (
    <div className="flex min-h-dvh flex-col lg:h-dvh bg-[#f6f5ef] text-[#193b36]">
      <AppHeader />
      <HomePage />
    </div>
  )
}
