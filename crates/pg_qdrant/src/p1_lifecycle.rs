//! Installed transactional source ledger and management APIs.
pgrx::extension_sql_file!(
    "../sql/statistics.sql",
    name = "p4_source_statistics",
    requires = [
        "p4_source_retrieve",
        "p2_query_admission",
        qdrant_internal::p1_statistics
    ]
);
pgrx::extension_sql_file!(
    "../sql/payload.sql",
    name = "p1_declared_payload",
    requires = ["p1_transaction_capture"]
);
pgrx::extension_sql_file!(
    "../sql/retrieve.sql",
    name = "p4_source_retrieve",
    requires = ["p1_consumer_contract", qdrant_internal::p1_retrieve]
);
pgrx::extension_sql_file!(
    "../sql/ledger.sql",
    name = "p1_transaction_capture",
    requires = [qdrant, qdrant_internal]
);
pgrx::extension_sql_file!(
    "../sql/representations.sql",
    name = "p1_representations",
    requires = ["p1_management"]
);
pgrx::extension_sql_file!(
    "../sql/consumer.sql",
    name = "p1_consumer_contract",
    requires = ["p1_representations"]
);

pgrx::extension_sql_file!(
    "../sql/context_discovery.sql",
    name = "p2_context_discovery_admission",
    requires = ["p2_recommendation_admission"]
);
pgrx::extension_sql_file!(
    "../sql/feedback.sql",
    name = "p2_feedback_admission",
    requires = ["p2_recommendation_admission"]
);
pgrx::extension_sql_file!(
    "../sql/mmr.sql",
    name = "p2_mmr_admission",
    requires = ["p2_recommendation_admission"]
);
pgrx::extension_sql_file!(
    "../sql/generations.sql",
    name = "p1_native_generations",
    requires = ["p1_consumer_contract", "p3_generation_reservations"]
);
pgrx::extension_sql_file!(
    "../sql/retirements.sql",
    name = "p1_native_retirements",
    requires = ["p1_native_generations"]
);
pgrx::extension_sql_file!(
    "../sql/configuration.sql",
    name = "p3_index_configuration",
    requires = ["p1_native_generations", "p1_management"]
);
pgrx::extension_sql_file!(
    "../sql/abandoned.sql",
    name = "p1_abandoned_generations",
    requires = ["p1_native_retirements"]
);
pgrx::extension_sql_file!(
    "../sql/compaction.sql",
    name = "p3_outbox_compaction",
    requires = ["p1_abandoned_generations"]
);
pgrx::extension_sql_file!(
    "../sql/management.sql",
    name = "p1_management",
    requires = ["p1_declared_payload"]
);
pgrx::extension_sql_file!(
    "../sql/ddl.sql",
    name = "p1_source_ddl",
    requires = ["p1_transaction_capture"]
);
pgrx::extension_sql_file!(
    "../sql/paging.sql",
    name = "p2_search_pages",
    requires = ["p2_query_admission"]
);
pgrx::extension_sql_file!(
    "../sql/query_modes.sql",
    name = "p2_mode_registry",
    requires = ["p1_representations"]
);

pgrx::extension_sql_file!(
    "../sql/recommendations.sql",
    name = "p2_recommendation_admission",
    requires = ["p1_representations"]
);
