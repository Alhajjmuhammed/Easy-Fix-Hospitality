from django.db import models
from django.contrib.auth import get_user_model
from django.core.validators import MinValueValidator
from restaurant.models import TableInfo, Product
from decimal import Decimal

User = get_user_model()

class Order(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('confirmed', 'Confirmed'),
        ('preparing', 'Preparing'),
        ('ready', 'Ready'),
        ('served', 'Served'),
        ('out_for_delivery', 'Out for Delivery'),
        ('delivered', 'Delivered'),
        ('cancelled', 'Cancelled'),
        ('customer_refused', 'Customer Refused'),
        ('kitchen_error', 'Kitchen Error'),
        ('quality_issue', 'Quality Issue'),
        ('wasted', 'Food Wasted'),
    ]
    
    PAYMENT_STATUS_CHOICES = [
        ('unpaid', 'Unpaid'),
        ('paid', 'Paid'),
        ('partial', 'Partial'),
        # Food given to the restaurant's own staff: never paid, never part of sales
        # (see orders/staff_meals.py and the StaffMeal record below)
        ('staff_meal', 'Staff meal'),
    ]
    
    ORDER_TYPE_CHOICES = [
        ('dine-in',  'Dine In'),
        ('delivery', 'Delivery'),
        ('pickup',   'Pickup'),
    ]

    order_number = models.CharField(max_length=20, unique=True)
    table_info = models.ForeignKey(TableInfo, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    ordered_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='orders_placed')
    confirmed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders_confirmed')
    entered_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders_entered')
    # Set only for delivery/pickup orders (no table): the restaurant owner the order
    # was placed with. Self-registered customers have no owner, so without this
    # remote orders could not be linked to a restaurant.
    restaurant_owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='remote_orders')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    order_type = models.CharField(max_length=20, choices=ORDER_TYPE_CHOICES, default='dine-in')
    delivery_address = models.TextField(blank=True, default='')
    delivery_phone = models.CharField(max_length=30, blank=True, default='')
    delivery_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    delivery_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    # Fee charged on this delivery order (fixed when the order is placed; 0 otherwise)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    delivery_fee_taxed = models.BooleanField(default=False)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    payment_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default='unpaid')
    reason_if_cancelled = models.TextField(blank=True)
    special_instructions = models.TextField(blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    preparing_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        table_num = self.table_info.tbl_no if self.table_info else 'Unknown'
        owner = self.get_owner()
        restaurant = owner.restaurant_name if owner else 'Unknown'
        return f"Order {self.order_number} - Table {table_num} ({restaurant})"
    
    @property
    def owner(self):
        """Get the owner this order belongs to through the customer"""
        if self.restaurant_owner_id:
            return self.restaurant_owner
        return self.ordered_by.get_owner()
    
    def get_owner(self):
        """Alternative method to get owner for consistency"""
        return self.owner

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        # Keep the status-change push signal's baseline in step with the database.
        if fields is None or 'status' in fields:
            self._loaded_status = self.__dict__.get('status')
        if fields is None or 'payment_status' in fields:
            self._loaded_payment_status = self.__dict__.get('payment_status')

    @property
    def display_instructions(self):
        """special_instructions without the internal [offline:...] de-duplication tags."""
        import re
        return re.sub(r'\[offline(?:-append)?:[^\]]*\]', '', self.special_instructions or '').strip()
    
    def get_total_products(self):
        return sum(item.quantity for item in self.order_items.all())
    
    def is_marketplace_order(self):
        """marketplace_link add-on: True for orders that came from EasyFix Marketplace."""
        return hasattr(self, 'marketplace_order')
    
    def get_subtotal(self):
        """Get subtotal before tax and discounts"""
        return sum(item.get_subtotal() for item in self.order_items.all())
    
    def get_total_discount(self):
        """Calculate total discount amount from promotional items"""
        if self.is_marketplace_order():
            return Decimal('0.00')  # marketplace_link: prices are final
        total_discount = Decimal('0.00')
        for item in self.order_items.all():
            if not hasattr(item.product, 'get_active_promotion'):
                continue
            promo = item.product.get_active_promotion()
            if promo:
                # Derive discount directly from promotion — no 2nd DB query
                discount_per_item = item.product.price * (promo.discount_percentage / Decimal('100'))
                total_discount += discount_per_item * item.quantity
        return total_discount
    
    @staticmethod
    def compute_total(food_subtotal, tax_rate, delivery_fee=Decimal('0'), fee_taxed=False):
        """The one formula for an order total: food + fee + tax (tax on the fee only if the restaurant chose so)."""
        food = Decimal(str(food_subtotal))
        fee = Decimal(str(delivery_fee or 0))
        taxable = food + (fee if fee_taxed else Decimal('0'))
        from decimal import ROUND_HALF_UP
        # Rounded to the cent here (half up, as PostgreSQL stores it), so the total shown at
        # checkout and the total stored are always the same number on every database
        return (food + fee + taxable * Decimal(str(tax_rate))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def get_tax_amount(self):
        """Calculate tax from stored order total — historically accurate regardless of current tax rate."""
        tax = self.total_amount - self.get_subtotal() - (self.delivery_fee or Decimal('0'))
        return max(Decimal('0.00'), tax)

    def charged_tax_rate(self, subtotal=None):
        """
        Tax rate this order was actually charged at, recovered from the stored total.
        Call it BEFORE items change; pass the pre-change food subtotal if already known.
        """
        if subtotal is None:
            subtotal = self.get_subtotal()
        subtotal = Decimal(str(subtotal))
        fee = self.delivery_fee or Decimal('0')
        base = subtotal + (fee if self.delivery_fee_taxed else Decimal('0'))
        if base > 0 and self.total_amount:
            rate = max(Decimal('0'), (self.total_amount - subtotal - fee) / base)
            # The stored total is rounded to the cent, so the ratio is a hair off the rate the
            # restaurant set (e.g. 0.16000032). Prefer the 4-decimal rate (Restaurant.tax_rate's
            # precision) when it gives back exactly the stored total — then a later total for a new
            # subtotal is what compute_total gives at that rate, and labels read 16.0%.
            snapped = rate.quantize(Decimal('0.0001'))
            if self.compute_total(subtotal, snapped, fee, self.delivery_fee_taxed) == self.total_amount:
                return snapped
            return rate
        return self._get_tax_rate_decimal()

    def total_for_subtotal(self, food_subtotal, tax_rate):
        """New total after items change: same tax rate, delivery fee kept as charged.
        A staff meal is worth its menu price only (staff are not charged tax or a fee)."""
        if self.payment_status == 'staff_meal':
            return self.compute_total(food_subtotal, Decimal('0'), Decimal('0'), False)
        return self.compute_total(food_subtotal, tax_rate, self.delivery_fee, self.delivery_fee_taxed)
    
    def _get_tax_rate_decimal(self):
        """Resolve applicable tax rate for dine-in, delivery, and pickup orders."""
        if self.table_info:
            return self.table_info.get_tax_rate()
        # Delivery/pickup: look up the restaurant linked to the ordering customer.
        _owner = self.restaurant_owner if self.restaurant_owner_id else (self.ordered_by.owner if self.ordered_by else None)
        if _owner:
            from restaurant.models_restaurant import Restaurant as _Restaurant
            from django.db.models import Q as _Q
            _r = _Restaurant.objects.filter(
                _Q(main_owner=_owner) | _Q(branch_owner=_owner)
            ).first()
            if _r and _r.tax_rate:
                return _r.tax_rate
        return Decimal('0')

    @property
    def tax_rate(self):
        """Tax rate as percentage for display"""
        return float(self._get_tax_rate_decimal() * 100)

    @property
    def charged_tax_percentage(self):
        """Tax % this order was CHARGED (receipt labels), from the stored total — today's rate
        may have changed since. Same rule as orders.printing._charged_amounts."""
        subtotal = self.get_subtotal()
        if self.total_amount and self.total_amount >= subtotal:
            return float(self.charged_tax_rate(subtotal) * 100)
        return self.tax_rate

    def get_total(self):
        """Get final total including tax and delivery fee"""
        subtotal = self.get_subtotal()
        tax = self.get_tax_amount()
        return subtotal + tax + (self.delivery_fee or Decimal('0'))

    def calculate_total(self):
        subtotal = sum(item.get_subtotal() for item in self.order_items.all())
        self.total_amount = self.total_for_subtotal(subtotal, self._get_tax_rate_decimal())
        return self.total_amount
    
    def is_table_occupying(self):
        """Check if this order should occupy the table"""
        # Table is occupied if order is active (not cancelled or paid)
        return (self.status not in ['cancelled', 'customer_refused', 'kitchen_error', 'quality_issue', 'wasted']
                and self.payment_status not in ('paid', 'staff_meal'))

    @property
    def is_staff_meal(self):
        return self.payment_status == 'staff_meal'
    
    def occupy_table(self):
        """Mark the table as occupied by this order"""
        if self.table_info and self.is_table_occupying():
            self.table_info.is_available = False
            self.table_info.save(update_fields=['is_available'])

    def reopen_for_new_items(self):
        """New items were added. An order that was already ready/served goes back to
        'confirmed', so the kitchen and bar see it again — the new items used to stay hidden
        under 'served' (the station screens only list pending to ready). Returns True if reopened."""
        if self.status not in ('ready', 'served'):
            return False
        self.status = 'confirmed'
        self.ready_at = None
        self.served_at = None
        self.save(update_fields=['status', 'ready_at', 'served_at'])
        return True

    def release_table(self):
        """Release the table when order is completed or cancelled"""
        if not self.table_info:
            return
        from django.db import transaction
        with transaction.atomic():
            table = TableInfo.objects.select_for_update(of=('self',)).get(pk=self.table_info_id)
            other_active = Order.objects.filter(
                table_info=table,
                status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
                payment_status__in=['unpaid', 'partial']
            ).exclude(id=self.id).exists()
            if not other_active:
                table.is_available = True
                table.save(update_fields=['is_available'])
    
    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        
        # Occupy table when order is created
        if is_new:
            self.occupy_table()
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['payment_status']),
            models.Index(fields=['created_at']),
            models.Index(fields=['table_info', 'status']),          # Compound index for common queries
            models.Index(fields=['table_info', 'payment_status']),  # Payment status lookups
            models.Index(fields=['ordered_by']),                    # User order history
            models.Index(fields=['created_at', 'status']),          # Date-filtered status reports
        ]

class StaffMeal(models.Model):
    """
    Who ate a staff meal (the order itself has payment_status='staff_meal'). The staff member is
    picked from the restaurant's staff, or typed when not in the list; role and approver optional.
    """
    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name='staff_meal')
    staff = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='staff_meals_eaten')
    staff_name = models.CharField(max_length=150)
    staff_role = models.CharField(max_length=60, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)
    recorded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='staff_meals_recorded')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Staff meal {self.staff_name} - order {self.order_id}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='order_items')
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True)
    quantity = models.IntegerField(default=1, validators=[MinValueValidator(1)])
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    special_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Units of dish stock this line really took (stock never goes below 0, see orders/stock.py).
    # None = line from before that rule: it took its full quantity.
    stock_taken = models.IntegerField(null=True, blank=True)

    def __str__(self):
        product_name = self.product.name if self.product else '[deleted product]'
        return f"{self.quantity}x {product_name} for Order {self.order.order_number}"

    @property
    def stock_short(self):
        """How many of this line were ordered beyond the stock that was left (0 = no warning).

        Only when the dish HAD some stock but not enough. A dish at 0 can't be told apart from a
        dish whose stock the restaurant doesn't count (every dish starts at 0), so it never warns."""
        if not self.stock_taken:               # None (older line) or 0 (not counted / already out)
            return 0
        return max(0, self.quantity - self.stock_taken)
    
    def get_subtotal(self):
        return self.quantity * self.unit_price
    
    def get_total_price(self):
        """Get total price considering current promotional pricing"""
        # Use current promotional price if available
        if hasattr(self.product, 'get_current_price'):
            current_price = self.product.get_current_price()
            return self.quantity * current_price
        return self.get_subtotal()
    
    def save(self, *args, **kwargs):
        if self.unit_price is None and self.product:
            self.unit_price = self.product.price
        super().save(*args, **kwargs)


class BillRequest(models.Model):
    """Model to track customer bill requests"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
    ]
    
    table_info = models.ForeignKey(TableInfo, on_delete=models.SET_NULL, null=True, blank=True, related_name='bill_requests')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='bill_requests')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='bill_requests_completed')
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['created_at']),
            models.Index(fields=['table_info', 'status']),
        ]
    
    def __str__(self):
        tbl = self.table_info.tbl_no if self.table_info else 'N/A'
        return f"Bill Request - Table {tbl} ({self.status})"

    @property
    def owner(self):
        """Get the restaurant owner this bill request belongs to"""
        if self.table_info:
            return self.table_info.get_owner()
        return None


# Import PrintJob model
from .models_printjob import PrintJob


class DeliveryRider(models.Model):
    VEHICLE_CHOICES = [
        ('motorcycle', 'Motorcycle'),
        ('bicycle', 'Bicycle'),
        ('car', 'Car'),
        ('foot', 'On Foot'),
    ]

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='rider_profile'
    )
    owner = models.ForeignKey(
        User, on_delete=models.SET_NULL, related_name='delivery_riders',
        limit_choices_to={'role__name__in': ['owner', 'main_owner', 'branch_owner']},
        null=True, blank=True,
    )
    vehicle_type = models.CharField(max_length=20, choices=VEHICLE_CHOICES, default='motorcycle')
    is_available = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    # Last known GPS position — updated by rider's phone every ~5 s during active delivery
    current_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    current_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    last_location_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        name = self.user.get_full_name() or self.user.username
        return f"{name} ({self.get_vehicle_type_display()})"

    class Meta:
        ordering = ['user__first_name', 'user__username']


class DeliveryAssignment(models.Model):
    STATUS_CHOICES = [
        ('assigned', 'Assigned'),
        ('picked_up', 'Picked Up'),
        ('delivered', 'Delivered'),
        ('failed', 'Failed'),
    ]

    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name='delivery_assignment'
    )
    rider = models.ForeignKey(
        DeliveryRider, on_delete=models.PROTECT, related_name='assignments'
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='assigned')
    assigned_at = models.DateTimeField(auto_now_add=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"Delivery #{self.order.order_number} → {self.rider}"

    class Meta:
        ordering = ['-assigned_at']


from .models_feedback import OrderRating  # noqa: E402,F401  (customer ratings)
from .models_sms import SmsAccount, SmsLog  # noqa: E402,F401  (customer text messages)
