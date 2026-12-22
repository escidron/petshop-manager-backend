"""add_fiscal_nfce_module

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
Create Date: 2026-12-14 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d2e3f4a5b6c7"
down_revision: Union[str, Sequence[str], None] = "c1d2e3f4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE products
            ADD COLUMN IF NOT EXISTS origem VARCHAR(2) DEFAULT '0';

        CREATE TABLE IF NOT EXISTS tenant_fiscal_configs (
            id SERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL UNIQUE REFERENCES tenants(id) ON DELETE CASCADE,
            addon_package_id VARCHAR(50) NOT NULL DEFAULT 'nfce_starter',
            addon_status VARCHAR(30) NOT NULL DEFAULT 'inactive',
            addon_price_cents INTEGER NOT NULL DEFAULT 0,
            addon_activated_at TIMESTAMPTZ,
            is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            environment VARCHAR(20) NOT NULL DEFAULT 'homologacao',
            provider_override VARCHAR(30),
            cnpj VARCHAR(14),
            razao_social VARCHAR(200),
            nome_fantasia VARCHAR(200),
            inscricao_estadual VARCHAR(30),
            regime_tributario INTEGER NOT NULL DEFAULT 1,
            codigo_municipio_ibge VARCHAR(7),
            csc_id VARCHAR(20),
            csc_token_encrypted TEXT,
            focus_company_id VARCHAR(100),
            focus_token_homologacao_encrypted TEXT,
            focus_token_producao_encrypted TEXT,
            certificate_subject VARCHAR(255),
            certificate_uploaded_at TIMESTAMPTZ,
            certificate_expires_at TIMESTAMPTZ,
            nfce_serie INTEGER NOT NULL DEFAULT 1,
            nfce_next_number INTEGER NOT NULL DEFAULT 1,
            auto_emit_on_sale BOOLEAN NOT NULL DEFAULT FALSE,
            default_cfop VARCHAR(10) NOT NULL DEFAULT '5102',
            default_csosn VARCHAR(10) NOT NULL DEFAULT '102',
            default_origem VARCHAR(2) NOT NULL DEFAULT '0',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_tenant_fiscal_configs_tenant_id
            ON tenant_fiscal_configs (tenant_id);

        CREATE TABLE IF NOT EXISTS fiscal_documents (
            id SERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
            ref VARCHAR(80) NOT NULL UNIQUE,
            model VARCHAR(5) NOT NULL DEFAULT '65',
            environment VARCHAR(20) NOT NULL DEFAULT 'homologacao',
            provider VARCHAR(30) NOT NULL DEFAULT 'mock',
            status VARCHAR(30) NOT NULL DEFAULT 'pending',
            numero INTEGER,
            serie INTEGER,
            chave_acesso VARCHAR(44),
            protocolo VARCHAR(50),
            total_products_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            discount_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            customer_cpf VARCHAR(14),
            danfe_url TEXT,
            xml_url TEXT,
            qrcode_url TEXT,
            cancel_xml_url TEXT,
            sefaz_status_code VARCHAR(20),
            sefaz_message TEXT,
            error_code VARCHAR(60),
            error_message TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 1,
            next_retry_at TIMESTAMPTZ,
            raw_request_payload JSON,
            raw_response_payload JSON,
            authorized_at TIMESTAMPTZ,
            cancelled_at TIMESTAMPTZ,
            cancel_reason VARCHAR(255),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_tenant_id
            ON fiscal_documents (tenant_id);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_sale_id
            ON fiscal_documents (sale_id);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_status
            ON fiscal_documents (status);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_chave_acesso
            ON fiscal_documents (chave_acesso);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_next_retry_at
            ON fiscal_documents (next_retry_at);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_tenant_created
            ON fiscal_documents (tenant_id, created_at);
        CREATE INDEX IF NOT EXISTS ix_fiscal_documents_tenant_status
            ON fiscal_documents (tenant_id, status);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_fiscal_documents_active_sale
            ON fiscal_documents (sale_id)
            WHERE status IN ('pending', 'processing', 'authorized');

        CREATE TABLE IF NOT EXISTS fiscal_event_logs (
            id SERIAL PRIMARY KEY,
            fiscal_document_id INTEGER NOT NULL REFERENCES fiscal_documents(id) ON DELETE CASCADE,
            tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            event_type VARCHAR(50) NOT NULL,
            details JSON,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_fiscal_event_logs_document_id
            ON fiscal_event_logs (fiscal_document_id);
        CREATE INDEX IF NOT EXISTS ix_fiscal_event_logs_tenant_id
            ON fiscal_event_logs (tenant_id);
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE IF EXISTS fiscal_event_logs;
        DROP TABLE IF EXISTS fiscal_documents;
        DROP TABLE IF EXISTS tenant_fiscal_configs;
        ALTER TABLE products DROP COLUMN IF EXISTS origem;
    """)
