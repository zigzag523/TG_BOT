"""Local SKU review backlog; exact same-owner/account store and revision CAS."""
from datetime import timezone
from core.sku_review_journal import SKU_REVIEW_SLOTS, sku_review_entry
from .scope_catalog import _valid_catalog_observation
from .support import iso


class ScopeSkuReviewJournalMixin:
    def _sku_journal_binding(self, c, binding):
        self._calendar_binding(c, binding, required_features=("sales_stats", "items_list"))
        shop = c.execute("SELECT updated_at FROM playerok_connections WHERE user_id=? AND id=? "
                         "AND playerok_account_id=? AND encrypted_credentials_reference=?",
                         (self.user_id, self.connection_id, binding["account_id"], binding["credentials_ref"])).fetchone()
        if shop is None or shop["updated_at"] != binding["connection_updated_at"]:
            raise PermissionError()
        return shop["updated_at"]

    def _sku_cached_observation(self, c, item_id, boundary, *, created=False):
        now = self._repo.clock().astimezone(timezone.utc)
        verified_after = _valid_catalog_observation(boundary, now)
        cache = c.execute("SELECT synced_at FROM items_cache WHERE user_id=? AND connection_id=? AND item_id=?",
                          (self.user_id,self.connection_id,item_id)).fetchall()
        seen = _valid_catalog_observation(cache[0]["synced_at"], now) if len(cache) == 1 else None
        # Exact cached record after current connection's last update only.
        # This is still a local observation, not proof of current ownership.
        if not verified_after or not seen or seen <= verified_after:
            if created:
                raise ValueError("sku_cache_unverified")
            return None
        rows = self._catalog_raw_observations(c, item_id, 1)
        stamp = _valid_catalog_observation(rows[0]["collected_at"], now) if rows else None
        if not stamp or stamp <= verified_after:
            return None
        facts = self._catalog_observation_values(rows[0])
        if facts["price"] is None and facts["status"] is None:
            return None
        return {"at": iso(stamp), **facts}

    def _sku_journal_rows(self, c, binding):
        rows = c.execute("SELECT slot,revision,item_id,review_kind,due_on,state,baseline_at,baseline_price,"
                         "baseline_status,followup_at,followup_price,followup_status,updated_at "
                         "FROM sku_review_journal WHERE user_id=? AND connection_id=? AND account_id=? ORDER BY slot",
                         (self.user_id,self.connection_id,binding["account_id"])).fetchall()
        by_slot = {row["slot"]: row for row in rows}
        output=[]
        for slot in range(1,SKU_REVIEW_SLOTS+1):
            row=by_slot.get(slot)
            entry=None
            if row is not None and row["item_id"] is not None:
                entry={"item_id":row["item_id"],"kind":row["review_kind"],"due_on":row["due_on"],
                       "state":row["state"],"updated_at":row["updated_at"]}
                for part in ("baseline","followup"):
                    entry[part]=({"at":row[f"{part}_at"],"price":row[f"{part}_price"],"status":row[f"{part}_status"],"source":"local_raw_snapshot_v1"}
                                 if row[f"{part}_at"] is not None else None)
            output.append({"slot":slot,"revision":row["revision"] if row is not None else 0,"entry":entry})
        return output

    def sku_journal_rows(self,binding):
        with self._db.tx(write=False) as c:
            self._sku_journal_binding(c,binding)
            return self._sku_journal_rows(c,binding)

    def sku_journal_validate_binding(self,binding):
        with self._db.tx(write=False) as c:
            self._sku_journal_binding(c,binding)

    def sku_journal_set(self,binding,slot,revision,operation,entry):
        if (type(slot) is not int or not 1<=slot<=SKU_REVIEW_SLOTS or type(revision) is not int
                or not 0<=revision<2**63-1 or operation not in ("create","review","clear")
                or (operation!="create" and entry is not None)):
            raise ValueError("invalid_sku_review_slot")
        with self._db.tx() as c:
            boundary=self._sku_journal_binding(c,binding)
            scope=(self.user_id,self.connection_id,binding["account_id"])
            row=c.execute("SELECT revision,item_id,review_kind,due_on,state,baseline_at,baseline_price,"
                          "baseline_status,followup_at,followup_price,followup_status FROM sku_review_journal "
                          "WHERE user_id=? AND connection_id=? AND account_id=? AND slot=?",(*scope,slot)).fetchone()
            current=row["revision"] if row else 0
            if revision!=current:
                raise ValueError("stale_sku_review")
            item=row["item_id"] if row else None
            if operation=="create":
                if item is not None:
                    raise ValueError("sku_review_slot_occupied")
                value=sku_review_entry(entry,self._repo.clock().astimezone(timezone.utc).date())
                if c.execute("SELECT 1 FROM sku_review_journal WHERE user_id=? AND connection_id=? AND account_id=? "
                             "AND item_id=? AND review_kind=? AND state='planned'",
                             (*scope,value["item_id"],value["kind"])).fetchone():
                    raise ValueError("duplicate_sku_review")
                baseline=self._sku_cached_observation(c,value["item_id"],boundary,created=True)
                base=tuple(baseline[key] for key in ("at","price","status")) if baseline else (None,)*3
                c.execute("INSERT INTO sku_review_journal(user_id,connection_id,account_id,slot,revision,item_id,"
                          "review_kind,due_on,state,baseline_at,baseline_price,baseline_status,actor_telegram_id,updated_at) "
                          "VALUES (?,?,?,?,?,?,?,?,'planned',?,?,?,?,?) "
                          "ON CONFLICT(user_id,connection_id,account_id,slot) DO UPDATE SET revision=excluded.revision,"
                          "item_id=excluded.item_id,review_kind=excluded.review_kind,due_on=excluded.due_on,state='planned',"
                          "baseline_at=excluded.baseline_at,baseline_price=excluded.baseline_price,baseline_status=excluded.baseline_status,"
                          "followup_at=NULL,followup_price=NULL,followup_status=NULL,actor_telegram_id=excluded.actor_telegram_id,"
                          "updated_at=excluded.updated_at",
                          (*scope,slot,current+1,value["item_id"],value["kind"],value["due_on"],*base,binding["actor"],self._now()))
            elif operation=="review":
                if item is None:
                    raise ValueError("sku_review_missing")
                # A later observation must be later than baseline and any prior
                # follow-up, or unknown; no reconstruction from compacted data.
                follow=self._sku_cached_observation(c,item,boundary)
                newer=(follow is not None and row["baseline_at"] is not None
                       and follow["at"]>row["baseline_at"]
                       and (row["followup_at"] is None or follow["at"]>row["followup_at"]))
                if row["state"]!="reviewed" or newer:
                    facts=tuple(follow[key] for key in ("at","price","status")) if newer else (
                        row["followup_at"],row["followup_price"],row["followup_status"])
                    c.execute("UPDATE sku_review_journal SET state='reviewed',revision=?,followup_at=?,followup_price=?,"
                              "followup_status=?,actor_telegram_id=?,updated_at=? WHERE user_id=? AND connection_id=? AND account_id=? AND slot=?",
                              (current+1,*facts,binding["actor"],self._now(),*scope,slot))
            elif item is not None:
                c.execute("UPDATE sku_review_journal SET item_id=NULL,review_kind=NULL,due_on=NULL,state=NULL,"
                          "baseline_at=NULL,baseline_price=NULL,baseline_status=NULL,followup_at=NULL,followup_price=NULL,"
                          "followup_status=NULL,revision=?,actor_telegram_id=?,updated_at=? "
                          "WHERE user_id=? AND connection_id=? AND account_id=? AND slot=?",
                          (current+1,binding["actor"],self._now(),*scope,slot))
            return self._sku_journal_rows(c,binding)
