from fastapi import APIRouter
from app.modules.users.router import router as users_router
from app.modules.clients.router import router as clients_router
from app.modules.tenants.router import router as tenants_router
from app.modules.pets.router import router as pets_router
from app.modules.products.router import router as products_router
from app.modules.tenant_services.router import router as tenant_services_router
from app.modules.appointments.router import router as appointments_router
from app.modules.auth.router import router as auth_router
from app.modules.address.router import router as address_router
from app.modules.onboarding.router import router as onboarding_router
from app.modules.packages.router import router as packages_router
from app.modules.sales.router import router as sales_router
from app.modules.client_packages.router import router as client_packages_router
from app.modules.subscriptions.router import router as subscriptions_router
from app.modules.webhooks.router import router as webhooks_router
from app.modules.suppliers.router import router as suppliers_router
from app.modules.employees.router import router as employees_router, public_router as public_employees_router
from app.modules.commissions.router import router as commissions_router
from app.modules.waiting_list.router import router as waiting_list_router
from app.modules.whatsapp.router import router as whatsapp_router
from app.modules.observability.router import router as observability_router
from app.modules.dashboard.router import router as dashboard_router
from app.modules.cash_register.router import router as cash_router
from app.modules.financial.router import router as financial_router, operational_router, payroll_router, bills_router
from app.modules.fiscal.router import router as fiscal_router, cron_router as fiscal_cron_router
from app.modules.daycare.router import router as daycare_router

api_router = APIRouter()

api_router.include_router(users_router)
api_router.include_router(suppliers_router)
api_router.include_router(employees_router)
api_router.include_router(public_employees_router)
api_router.include_router(commissions_router)
api_router.include_router(clients_router)
api_router.include_router(tenants_router)
api_router.include_router(pets_router)
api_router.include_router(products_router)
api_router.include_router(tenant_services_router)
api_router.include_router(appointments_router)
api_router.include_router(auth_router)
api_router.include_router(address_router)
api_router.include_router(onboarding_router)
api_router.include_router(packages_router)
api_router.include_router(sales_router)
api_router.include_router(client_packages_router)
api_router.include_router(subscriptions_router)
api_router.include_router(webhooks_router)
api_router.include_router(waiting_list_router)
api_router.include_router(whatsapp_router)
api_router.include_router(observability_router)
api_router.include_router(dashboard_router)
api_router.include_router(cash_router)
api_router.include_router(financial_router)
api_router.include_router(operational_router)
api_router.include_router(payroll_router)
api_router.include_router(bills_router)
api_router.include_router(fiscal_router)
api_router.include_router(fiscal_cron_router)
api_router.include_router(daycare_router)



