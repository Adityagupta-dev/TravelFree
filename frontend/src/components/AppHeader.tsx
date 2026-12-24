export default function AppHeader() {
  return (
    <header className="border-b border-[#d9dfd4] bg-white">
      <div className="mx-auto flex max-w-6xl items-center gap-3 px-5 py-4 sm:px-8">
        <span className="flex size-10 items-center justify-center rounded-xl bg-[#153c38] text-[#d7edaa]" aria-hidden="true">
          <svg viewBox="0 0 32 32" fill="none" className="size-7" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M9 24c0-6 14-7 14-14 0-3-3-5-7-5" />
            <circle cx="9" cy="24" r="2" fill="#153c38" />
            <circle cx="16" cy="5" r="2" fill="#153c38" />
          </svg>
        </span>
        <span className="text-xl font-bold tracking-tight">TravelFree</span>
      </div>
    </header>
  )
}