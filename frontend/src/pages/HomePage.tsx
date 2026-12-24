import TripPlannerForm from '../components/TripPlannerForm'

export default function HomePage() {
  return (
    <main className="mx-auto max-w-4xl px-5 py-10 sm:px-8 sm:py-14">
      <div className="mb-7">
        <p className="text-xs font-semibold tracking-[0.18em] text-[#52715e] uppercase">Road trip planning</p>
        <h1 className="mt-3 text-4xl font-bold tracking-tight sm:text-5xl">Plan your next drive</h1>
        <p className="mt-3 text-base leading-7 text-[#50655e]">Enter your trip and vehicle details to prepare your road trip plan.</p>
      </div>
      <TripPlannerForm />
    </main>
  )
}