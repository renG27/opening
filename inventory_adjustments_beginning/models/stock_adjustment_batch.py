# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import UserError
import logging

_logger = logging.getLogger(__name__)

class StockOpeningBatch(models.Model):
    _name = 'stock.opening.batch'
    _description = 'Opening Balance Batch'
    _order = 'id desc'

    name = fields.Char(string='Reference', required=True, copy=False, readonly=True, states={'draft': [('readonly', False)]}, default=lambda self: _('New'))
    user_id = fields.Many2one('res.users', string='Responsible', default=lambda self: self.env.user, readonly=True)
    date = fields.Datetime(string='Date', default=fields.Datetime.now)
    reason = fields.Text(string='Reason')
    state = fields.Selection([('draft', 'Draft'),('in_progress', 'In Progress'),('done', 'Done'),('cancel', 'Cancelled')], string='Status', default='draft', readonly=True, copy=False)

    line_ids = fields.One2many('stock.opening.batch.line', 'batch_id', string='Adjustments')
    is_stock_manager = fields.Boolean(compute='_compute_is_stock_manager')
    currency_id = fields.Many2one('res.currency', default=lambda self: self.env.company.currency_id, required=True)

    # --- HEADER FIELDS ---
    journal_entry_id = fields.Many2one(
        'account.move',
        string='Source Journal Entry',
        domain="[('state', '=', 'posted'), ('move_type', '=', 'entry')]",
        help="Pilih Jurnal Manual (MISC) yang berisi saldo awal.",
        required=True
    )
    
    manual_journal_ref = fields.Char(
        string='Reference Override',
        help="Referensi yang akan ditempel ke Jurnal Stok."
    )

    # --- SUMMARY / RECONCILIATION TAB ---
    summary_ids = fields.One2many('stock.opening.summary', 'batch_id', string='Reconciliation Summary')
    
    # --- TOTALS (LOGIC BARU) ---
    # 1. Total Fisik (Semua)
    total_inventory_value = fields.Monetary(string="Total Inventory", compute='_compute_batch_totals', currency_field='currency_id')
    
    # 2. Total Target (Hanya yang Dicentang)
    total_active_target = fields.Monetary(
        string="Target (Selected)", 
        compute='_compute_active_totals', 
        currency_field='currency_id',
        store=True,     # WAJIB: Agar tersimpan di database
        readonly=True   # WAJIB: Agar dipaksa hitung otomatis oleh Odoo
    )
    
    total_active_variance = fields.Monetary(
        string="Variance (Selected)", 
        compute='_compute_active_totals', 
        currency_field='currency_id',
        store=True,     # WAJIB
        readonly=True   # WAJIB
    )

    # --- STATUS REKONSILIASI ---
    reconciliation_status = fields.Selection([
        ('empty', 'Not Calculated'),
        ('unbalanced', 'Unbalanced'),
        ('balanced', 'Matched')
    ], string='Reconciliation Status', compute='_compute_reconciliation_status', store=True)

    @api.depends('summary_ids', 'summary_ids.variance', 'summary_ids.to_override')
    def _compute_reconciliation_status(self):
        for batch in self:
            if not batch.summary_ids:
                batch.reconciliation_status = 'empty'
            else:
                relevant_summaries = batch.summary_ids.filtered(lambda s: s.to_override)
                # Gunakan toleransi float (misal 1.0)
                has_variance = any(abs(s.variance) > 1.0 for s in relevant_summaries)
                
                if has_variance:
                    batch.reconciliation_status = 'unbalanced'
                else:
                    batch.reconciliation_status = 'balanced'
    
    @api.depends('summary_ids.to_override', 'summary_ids.journal_value', 'summary_ids.variance')
    def _compute_active_totals(self):
        for batch in self:
            # === LOG DEBUG ===
            _logger.info(f"[DEBUG] Menghitung Total Active untuk Batch {batch.id} ({batch.name})")
            
            # Ambil hanya baris summary yang dicentang
            active_rows = batch.summary_ids.filtered(lambda s: s.to_override)
            
            total_target = sum(active_rows.mapped('journal_value'))
            total_variance = sum(active_rows.mapped('variance'))
            
            # === LOG DEBUG HASIL ===
            _logger.info(f"[DEBUG] Batch {batch.id}: Ditemukan {len(active_rows)} baris dicentang.")
            _logger.info(f"[DEBUG] Batch {batch.id}: Total Target = {total_target}, Total Variance = {total_variance}")

            # Hitung total
            batch.total_active_target = total_target
            batch.total_active_variance = total_variance

    @api.depends('line_ids.inventory_value')
    def _compute_batch_totals(self):
        for batch in self:
            batch.total_inventory_value = sum(batch.line_ids.mapped('inventory_value'))

    @api.onchange('journal_entry_id')
    def _onchange_journal_entry(self):
        if self.journal_entry_id and not self.manual_journal_ref:
            self.manual_journal_ref = self.journal_entry_id.name

    def _compute_is_stock_manager(self):
        for batch in self:
            batch.is_stock_manager = self.env.user.has_group('stock.group_stock_manager')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('stock.adjustment.batch') or _('New')
        return super().create(vals_list)

    def action_request_approval(self): self.write({'state': 'in_progress'})
    
    def action_clear_lines(self): 
        self.ensure_one()
        if self.state != 'draft': raise UserError(_("Only in Draft."))
        self.line_ids.unlink()
        self.summary_ids.unlink()

    def action_set_counts_to_zero(self):
        self.ensure_one()
        if self.state != 'draft': raise UserError(_("Only in Draft."))
        if self.line_ids: self.line_ids.write({'counted_qty': 0})

    # =========================================================
    # ACTION MANUAL: HITUNG ULANG TOTAL
    # =========================================================
    def action_recalculate_totals(self):
        """Memaksa perhitungan ulang field computed store=True"""
        _logger.info(">>> TOMBOL HITUNG ULANG DITEKAN <<<")
        for batch in self:
            _logger.info(f">>> Memproses Batch {batch.name} <<<")
            batch._compute_active_totals()
            batch._compute_batch_totals()
            batch._compute_reconciliation_status()
        return True

    # =========================================================
    # LOGIC 1: SUMMARY ENGINE (PERSIST SETTINGS)
    # =========================================================
    def action_refresh_summary(self):
        self.ensure_one()
        _logger.info(">>> REFRESH SUMMARY & DATA BARU DIBUAT <<<")
        
        # 1. BACKUP SETTINGAN LAMA
        existing_settings = {s.account_id.id: s.to_override for s in self.summary_ids}
        
        # 2. Hapus Data Lama
        self.summary_ids.unlink()
        
        if not self.journal_entry_id:
            return

        summary_vals = []
        
        # 3. Hitung Ulang Data
        inventory_data = {}
        for line in self.line_ids:
            acc_id = line.contra_account_id.id
            if acc_id not in inventory_data: inventory_data[acc_id] = 0.0
            inventory_data[acc_id] += line.inventory_value

        journal_data = {}
        for move_line in self.journal_entry_id.line_ids:
            val = move_line.debit or abs(move_line.balance) 
            if val > 0:
                acc_id = move_line.account_id.id
                if acc_id not in journal_data: journal_data[acc_id] = 0.0
                journal_data[acc_id] += val

        all_accounts = set(inventory_data.keys()) | set(journal_data.keys())

        # 4. Create Summary Lines (RESTORE SETTINGAN)
        for acc_id in all_accounts:
            inv_val = inventory_data.get(acc_id, 0.0)
            jour_val = journal_data.get(acc_id, 0.0)
            
            should_override = existing_settings.get(acc_id, True)
            
            if inv_val != 0 or jour_val != 0:
                summary_vals.append({
                    'batch_id': self.id,
                    'account_id': acc_id,
                    'inventory_value': inv_val,
                    'journal_value': jour_val,
                    'variance': inv_val - jour_val,
                    'to_override': should_override 
                })
        
        self.env['stock.opening.summary'].create(summary_vals)


    # =========================================================
    # LOGIC 2: ACTION VALIDATE
    # =========================================================
    def action_validate(self):
        self.ensure_one()

        # =========================================================
        # 1. SECURITY CHECK (SATPAM)
        # =========================================================
        # Hanya user dengan group 'stock.group_stock_manager' yang bisa lanjut.
        if not self.env.user.has_group('inventory_adjustments_beginning.group_opening_batch_manager'):
            raise UserError(_("Akses Ditolak! Hanya Manager Opening Batch yang boleh mem-validasi."))
        # =========================================================
        # 2. LOGIC VALIDASI
        # =========================================================
        self.action_refresh_summary()
        
        error_msgs = []
        for s in self.summary_ids:
            # Cek Variance HANYA jika akun tersebut dicentang (Override=True)
            if s.to_override and abs(s.variance) > 1.0:
                error_msgs.append(f"- {s.account_id.display_name}: Variance {s.variance:,.2f}")
        
        if error_msgs:
            raise UserError(_("Validasi Gagal! Akun berikut dicentang untuk Override tapi tidak Balance:\n" + "\n".join(error_msgs) + "\n\nSilakan perbaiki stok atau hilangkan centang 'Override' jika ingin mengabaikan akun ini."))

        if not self.line_ids: raise UserError(_("Tidak ada baris."))
        
        for line in self.line_ids:
            if not line.contra_account_id:
                raise UserError(_(f"Baris {line.product_id.name} belum punya Contra Account!"))

        # =========================================================
        # 3. PREPARE PICKING
        # =========================================================
        first_loc = self.line_ids[0].location_id
        warehouse = first_loc.warehouse_id or self.env['stock.warehouse'].search([('lot_stock_id', '=', first_loc.id)], limit=1)
        if not warehouse: warehouse = self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1)
        picking_type = warehouse.in_type_id
        
        picking_vals = {
            'picking_type_id': picking_type.id,
            'location_id': self.env.ref('stock.stock_location_locations_virtual').id,
            'location_dest_id': first_loc.id,
            'origin': self.manual_journal_ref or self.name,
            'ref': self.manual_journal_ref or '',
            'company_id': self.env.company.id,
        }
        picking = self.env['stock.picking'].create(picking_vals)

        # =========================================================
        # 4. CREATE MOVES
        # =========================================================
        Move = self.env['stock.move']
        for line in self.line_ids:
            if line.counted_qty <= 0: continue
            Move.create({
                'name': f"{self.name} - {line.product_id.name}",
                'product_id': line.product_id.id,
                'product_uom_qty': line.counted_qty,
                'product_uom': line.product_id.uom_id.id,
                'picking_id': picking.id,
                'location_id': picking.location_id.id,
                'location_dest_id': line.location_id.id,
                'price_unit': line.unit_cost, 
                'company_id': self.env.company.id,
            })

        picking.action_confirm()
        picking.action_assign()
        
        for move in picking.move_ids:
            original_line = self.line_ids.filtered(lambda l: l.product_id == move.product_id and l.location_id == move.location_dest_id)
            move.quantity_done = move.product_uom_qty
            if original_line and original_line[0].lot_id:
                if move.move_line_ids: move.move_line_ids.write({'lot_id': original_line[0].lot_id.id})

        # =========================================================
        # 5. EXECUTE (VALIDATE)
        # =========================================================
        picking.button_validate()

        # =========================================================
        # 6. ACCOUNTING OVERRIDE (Based on Checkbox)
        # =========================================================
        svls = picking.move_ids.stock_valuation_layer_ids
        account_moves = svls.account_move_id
        
        # Buat Map untuk akses cepat: {account_id: True/False}
        summary_map = {s.account_id.id: s.to_override for s in self.summary_ids}
        
        for move in account_moves:
            if move.state == 'posted': move.button_draft()
            if self.manual_journal_ref: move.ref = self.manual_journal_ref
            
            for line in move.line_ids:
                # Kita hanya 'membajak' sisi KREDIT (Contra)
                if line.credit > 0:
                    product = line.product_id
                    batch_line = self.line_ids.filtered(lambda l: l.product_id == product)
                    if batch_line:
                        target_account_id = batch_line[0].contra_account_id.id
                        
                        # Cek apakah akun ini dicentang user untuk di-override?
                        should_override = summary_map.get(target_account_id, False)
                        
                        if should_override:
                            # Action A: Pakai Akun Jurnal Asli (Override)
                            line.account_id = target_account_id
                        else:
                            # Action B: Biarkan Default (Gain/Loss Stock)
                            pass
            
            move.action_post()

        self.write({'state': 'done'})
        return True

class StockOpeningSummary(models.Model):
    _name = 'stock.opening.summary'
    _description = 'Opening Balance Reconciliation Summary'
    _order = 'account_id asc'

    batch_id = fields.Many2one('stock.opening.batch', string='Batch', ondelete='cascade')
    
    to_override = fields.Boolean(
        string='Override Journal?', 
        default=True,
        help="Centang: Ganti akun kredit dengan akun jurnal asli (Wajib Balance).\n"
             "Tidak Centang: Pakai akun Inventory Adjustment default (Abaikan Balance)."
    )
    
    account_id = fields.Many2one('account.account', string='Account', required=True)
    inventory_value = fields.Float(string='Total Stock (Input)', digits='Product Price')
    journal_value = fields.Float(string='Journal Target', digits='Product Price')
    variance = fields.Float(string='Variance', digits='Product Price')
    currency_id = fields.Many2one(related='batch_id.currency_id')