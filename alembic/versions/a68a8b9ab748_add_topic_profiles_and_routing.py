"""add_topic_profiles_and_routing

Revision ID: a68a8b9ab748
Revises: 3d36ae5b60e0
Create Date: 2026-12-16 20:19:56.262060

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a68a8b9ab748'
down_revision: Union[str, Sequence[str], None] = '3d36ae5b60e0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Применяет изменения схемы: создаёт профили тематик и поля маршрутизации."""
    op.create_table(
        'topic_profiles',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('exclude_keywords', sa.JSON(), nullable=False),
        sa.Column('hashtag', sa.String(length=100), nullable=True),
        sa.Column('custom_prompt', sa.Text(), nullable=True),
        sa.Column('target_channel', sa.String(length=255), nullable=True),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_topic_profiles_id'), 'topic_profiles', ['id'], unique=False)
    op.create_index(op.f('ix_topic_profiles_name'), 'topic_profiles', ['name'], unique=True)

    op.create_table(
        'topic_profile_keywords',
        sa.Column('profile_id', sa.Integer(), nullable=False),
        sa.Column('keyword_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['keyword_id'], ['keywords.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['profile_id'], ['topic_profiles.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('profile_id', 'keyword_id'),
    )

    op.add_column('news_items', sa.Column('profile_id', sa.Integer(), nullable=True))
    op.add_column('news_items', sa.Column('image_url', sa.String(length=1024), nullable=True))
    op.add_column('news_items', sa.Column('importance_score', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_news_items_profile_id'), 'news_items', ['profile_id'], unique=False)
    op.create_foreign_key(
        'fk_news_items_profile_id_topic_profiles',
        'news_items',
        'topic_profiles',
        ['profile_id'],
        ['id'],
        ondelete='SET NULL',
    )

    op.add_column('sources', sa.Column('profile_id', sa.Integer(), nullable=True))
    op.add_column(
        'sources',
        sa.Column('consecutive_failures', sa.Integer(), server_default='0', nullable=False),
    )
    op.add_column('sources', sa.Column('last_error', sa.Text(), nullable=True))
    op.drop_constraint(op.f('sources_url_key'), 'sources', type_='unique')
    op.create_index(op.f('ix_sources_profile_id'), 'sources', ['profile_id'], unique=False)
    op.create_index(op.f('ix_sources_url'), 'sources', ['url'], unique=False)
    op.create_unique_constraint('uq_source_profile_url', 'sources', ['profile_id', 'url'])
    op.create_foreign_key(
        'fk_sources_profile_id_topic_profiles',
        'sources',
        'topic_profiles',
        ['profile_id'],
        ['id'],
        ondelete='SET NULL',
    )


def downgrade() -> None:
    """Откатывает изменения схемы до предыдущей ревизии."""
    op.drop_constraint('fk_sources_profile_id_topic_profiles', 'sources', type_='foreignkey')
    op.drop_constraint('uq_source_profile_url', 'sources', type_='unique')
    op.drop_index(op.f('ix_sources_url'), table_name='sources')
    op.drop_index(op.f('ix_sources_profile_id'), table_name='sources')
    op.create_unique_constraint(
        op.f('sources_url_key'), 'sources', ['url'], postgresql_nulls_not_distinct=False
    )
    op.drop_column('sources', 'last_error')
    op.drop_column('sources', 'consecutive_failures')
    op.drop_column('sources', 'profile_id')

    op.drop_constraint('fk_news_items_profile_id_topic_profiles', 'news_items', type_='foreignkey')
    op.drop_index(op.f('ix_news_items_profile_id'), table_name='news_items')
    op.drop_column('news_items', 'importance_score')
    op.drop_column('news_items', 'image_url')
    op.drop_column('news_items', 'profile_id')

    op.drop_table('topic_profile_keywords')
    op.drop_index(op.f('ix_topic_profiles_name'), table_name='topic_profiles')
    op.drop_index(op.f('ix_topic_profiles_id'), table_name='topic_profiles')
    op.drop_table('topic_profiles')
