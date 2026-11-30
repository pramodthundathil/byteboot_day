import uuid

from django.db import models
from django.contrib.auth.models import User
from tenants.models import Company

class Lead(models.Model):
    STATUS_CHOICES = (
        ('NEW', 'New'),
        ('CONTACTED', 'Contacted'),
        ('FOLLOW_UP', 'Follow-up Required'),
        ('QUALIFIED', 'Qualified'),
        ('PROPOSAL_SENT', 'Proposal Sent'),
        ('NEGOTIATION', 'Negotiation'),
        ('TRIAL', 'On Trial'),
        ('WON', 'Won'),
        ('LOST', 'Lost'),
    )

    PRIORITY_CHOICES = (
        ('LOW', 'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH', 'High'),
        ('URGENT', 'Urgent'),
    )

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='leads')
    lead_number = models.CharField(max_length=50, help_text="e.g. LD-10001")
    company_name = models.CharField(max_length=255)
    contact_person = models.CharField(max_length=255)
    phone = models.CharField(max_length=50)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    
    source = models.CharField(max_length=100, default='Website', help_text="e.g. Website, Referral, Cold Call, Social Media")
    industry = models.CharField(max_length=100, blank=True)
    service_interested = models.CharField(max_length=255, help_text="e.g. Custom ERP, Web Development, Mobile App")
    estimated_value = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_leads')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_leads')
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='MEDIUM')
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='NEW')
    pipeline_stage = models.CharField(max_length=50, default='New')
    conversion_probability = models.IntegerField(default=20, help_text="Percentage 0-100")
    lost_reason = models.TextField(blank=True)
    
    notes = models.TextField(blank=True)
    next_followup_date = models.DateTimeField(null=True, blank=True)
    last_followup_date = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # ProFit Gym sync: tagged leads mirror the super admin Gym CRM (see crm/profit_sync.py).
    sync_to_profit = models.BooleanField(default=False, help_text="Mirror this lead to the ProFit Gym CRM")
    profit_sync_uid = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    profit_gym_id = models.IntegerField(null=True, blank=True, help_text="Gym created in ProFit by trial or conversion")
    profit_trial_ends_at = models.DateTimeField(null=True, blank=True)
    profit_changed_at = models.DateTimeField(null=True, blank=True)
    profit_needs_sync = models.BooleanField(default=False)
    profit_last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('company', 'lead_number')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.lead_number} - {self.company_name} ({self.contact_person})"

    @property
    def followup_status(self):
        """
        Calculates status: OVERDUE, TODAY, UPCOMING, UNSCHEDULED, COMPLETED
        """
        if self.status in ('WON', 'LOST'):
            return 'COMPLETED'
        if not self.next_followup_date:
            return 'UNSCHEDULED'
        from django.utils import timezone
        local_now = timezone.localtime(timezone.now()).date()
        local_fup = timezone.localtime(self.next_followup_date).date()
        if local_fup < local_now:
            return 'OVERDUE'
        elif local_fup == local_now:
            return 'TODAY'
        else:
            return 'UPCOMING'

    @property
    def followup_due_badge(self):
        """
        Returns display string and css style classes for timing badges
        """
        from django.utils import timezone
        if self.status in ('WON', 'LOST'):
            return {'label': 'Closed', 'class': 'bg-slate-100 text-slate-700 border-slate-300 dark:bg-slate-800 dark:text-slate-400 dark:border-slate-700 font-medium', 'type': 'COMPLETED'}
        if not self.next_followup_date:
            return {'label': 'No Follow-up Scheduled', 'class': 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800/80 dark:text-slate-400 dark:border-white/10 font-medium', 'type': 'UNSCHEDULED'}
        
        now = timezone.localtime(timezone.now())
        fup = timezone.localtime(self.next_followup_date)
        delta_days = (fup.date() - now.date()).days

        if delta_days < 0:
            abs_days = abs(delta_days)
            label = f"Overdue by {abs_days} day{'s' if abs_days > 1 else ''}"
            return {'label': label, 'class': 'bg-rose-50 text-rose-800 border-rose-300 dark:bg-red-950/80 dark:text-red-300 dark:border-red-800 font-bold', 'type': 'OVERDUE'}
        elif delta_days == 0:
            time_str = fup.strftime("%I:%M %p")
            return {'label': f"Today at {time_str}", 'class': 'bg-amber-50 text-amber-900 border-amber-300 dark:bg-amber-950/80 dark:text-amber-300 dark:border-amber-700 font-bold', 'type': 'TODAY'}
        elif delta_days == 1:
            time_str = fup.strftime("%I:%M %p")
            return {'label': f"Tomorrow ({time_str})", 'class': 'bg-sky-50 text-sky-900 border-sky-300 dark:bg-sky-950/80 dark:text-sky-300 dark:border-sky-800 font-bold', 'type': 'UPCOMING'}
        else:
            return {'label': f"In {delta_days} days ({fup.strftime('%d %b')})", 'class': 'bg-blue-50 text-blue-900 border-blue-300 dark:bg-blue-950/80 dark:text-blue-300 dark:border-blue-800 font-bold', 'type': 'UPCOMING'}


class LeadFollowup(models.Model):
    METHOD_CHOICES = (
        ('PHONE', 'Phone Call'),
        ('EMAIL', 'Email'),
        ('MEETING', 'In-Person Meeting'),
        ('WHATSAPP', 'WhatsApp Message'),
        ('VIDEO', 'Video Call'),
        ('SYSTEM', 'System Update'),
    )

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name='followups')
    staff = models.ForeignKey(User, on_delete=models.CASCADE)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='PHONE')
    interaction_time = models.DateTimeField(auto_now_add=True)
    summary = models.TextField()
    outcome = models.CharField(max_length=255, blank=True)
    next_action = models.CharField(max_length=255, blank=True)
    next_followup_date = models.DateTimeField(null=True, blank=True)
    profit_sync_uid = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    profit_needs_sync = models.BooleanField(default=False)
    external_staff_name = models.CharField(max_length=255, blank=True, help_text="Staff name when logged in ProFit")

    class Meta:
        ordering = ['-interaction_time']

    def __str__(self):
        return f"Followup for {self.lead.lead_number} by {self.staff.username}"


class Customer(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='customers')
    customer_code = models.CharField(max_length=50)
    name = models.CharField(max_length=255, help_text="Individual or Company Name")
    company_name = models.CharField(max_length=255, blank=True)
    email = models.EmailField()
    phone = models.CharField(max_length=50)
    
    billing_address = models.TextField()
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    country = models.CharField(max_length=100, default='India')
    pincode = models.CharField(max_length=20, blank=True)
    gstin = models.CharField(max_length=20, blank=True)
    place_of_supply = models.CharField(max_length=100, blank=True, help_text="State code or name for GST")
    
    credit_limit = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    payment_terms_days = models.IntegerField(default=30)
    tax_exempt = models.BooleanField(default=False)
    
    lead_reference = models.ForeignKey(Lead, on_delete=models.SET_NULL, null=True, blank=True, related_name='converted_customer')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('company', 'customer_code')
        ordering = ['name']

    def __str__(self):
        return f"{self.customer_code} - {self.name}"


class CustomerContact(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='contacts')
    name = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    designation = models.CharField(max_length=100, blank=True)
    is_primary = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name} ({self.customer.name})"


class ProfitSyncConfig(models.Model):
    """Single row holding the ProFit Gym CRM connection, editable under CRM > ProFit sync settings."""
    enabled = models.BooleanField(default=True)
    profit_url = models.CharField(max_length=255, blank=True, help_text="ProFit address, e.g. https://api.profit.example")
    token = models.CharField(max_length=128, blank=True, help_text="Shared secret; must match ProFit")
    target_company = models.ForeignKey(Company, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='+', help_text="Company that receives leads created in ProFit")
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls(pk=1)
