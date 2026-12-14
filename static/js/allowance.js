/* globals Quasar, Vue, _, windowMixin, LNbits, LOCALE */

window.app = Vue.createApp({
  el: '#vue',
  mixins: [window.windowMixin],
  data() {
    return {
      userLocale: navigator.language || 'en-GB',
      allowances: [],
      healthWarning: '',
      retryRequestBusy: false,
      healthTimer: null,
      historyDialog: {show: false, rows: [], selectedId: null, allowance: null, loading: false, error: false},
      historyColumns: [
        {name: 'scheduled', label: 'Scheduled payment', field: row => this.formatDatetime(new Date(row.scheduled_at * 1000).toISOString()), align: 'left'},
        {name: 'amount', label: 'Amount', field: row => row.details ? `${row.details.kind === 'sweep' ? 'up to ' : ''}${row.details.amount} ${row.details.currency || 'sats'}` : 'Not recorded', align: 'right'},
        {name: 'status', label: 'Status', field: 'outcome', align: 'left'},
        {name: 'actions', label: '', field: 'id', align: 'right'}
      ],
      currencies: [],
      fiatRates: {},
      allowanceTable: {
        columns: [
          {name: 'name', align: 'left', label: 'Description', field: 'name', sortable: true},
          {name: 'amount', align: 'right', label: 'Amount', field: 'amount', sortable: true, sort: (a, b) => {
            const numA = parseFloat(a);
            const numB = parseFloat(b);
            if (isNaN(numA) && isNaN(numB)) return 0;
            if (isNaN(numA)) return 1;
            if (isNaN(numB)) return -1;
            return numA - numB;
          }},
          {name: 'lightning_address', align: 'left', label: 'Recipient', field: row => this.recipientLabel(row), sortable: true},
          {name: 'frequency_type', align: 'left', label: 'Frequency', field: 'frequency_type', sortable: true, sort: (a, b) => {
            const order = ['once', 'minutely', 'hourly', 'daily', 'weekly', 'monthly', 'yearly']
            return order.indexOf(a) - order.indexOf(b)
          }},
          {name: 'next_payment_date', align: 'left', label: 'Next Payment', field: row => row.retry_resume_date || row.next_payment_date, sortable: true,
            sort: (a, b) => (Date.parse(a) || 0) - (Date.parse(b) || 0)},
          {name: 'last_success_time', align: 'left', label: 'Last Success', field: 'last_success_time', sortable: true},
          {name: 'status', align: 'center', label: 'Status', field: 'active', sortable: true, sort: (a, b, rowA, rowB) => {
            const getStatusValue = (row) => {
              if (row.last_error) return 2
              if (row.active) return 1
              return 0
            }
            return getStatusValue(rowA) - getStatusValue(rowB)
          }}
        ],
        pagination: {
          rowsPerPage: 10
        },
        filter: '',
        loading: false
      },
      formDialog: {
        show: false,
        loading: false,
        data: {}
      },
      kindOptions: [
        {label: 'Scheduled payment', value: 'payment'},
        {label: 'Sweep remaining balance', value: 'sweep'}
      ],
      timezoneChoices: [],
      frequencyOptions: [
        {label: 'Once', value: 'once'},
        {label: 'Minutely', value: 'minutely'},
        {label: 'Hourly', value: 'hourly'},
        {label: 'Daily', value: 'daily'},
        {label: 'Weekly', value: 'weekly'},
        {label: 'Monthly', value: 'monthly'},
        {label: 'Yearly', value: 'yearly'}
      ]
    }
  },
  methods: {
    async loadHealth() {
      if (!this.g?.user?.wallets?.length) return
      try {
        const responses = await Promise.all(this.g.user.wallets.map(wallet =>
          LNbits.api.request('GET', '/allowance/api/v1/health', wallet.inkey)))
        const checks = responses.map(response => response.data)
        if (checks.some(check => !check.scheduler_ok)) {
          this.healthWarning = 'The allowance scheduler is not healthy. Contact the server operator.'
        } else {
          const overdue = checks.reduce((sum, check) => sum + check.overdue, 0)
          const pending = checks.reduce((sum, check) => sum + check.pending, 0)
          this.healthWarning = overdue || pending ? `${overdue} overdue allowances; ${pending} unresolved payments. Check their status.` : ''
        }
      } catch (_) {
        this.healthWarning = 'Allowance status is unavailable. The extension may be disabled or unreachable.'
      }
    },
    async showHistory(row, selectedId = null) {
      const wallet = this.g.user.wallets.find(wallet => wallet.id === row.wallet)
      if (!wallet) return
      const previousRows = this.historyDialog.allowance?.id === row.id ? this.historyDialog.rows : []
      this.historyDialog = {show: true, rows: previousRows, selectedId, allowance: row, loading: true, error: false}
      const dialog = this.historyDialog
      try {
        const [history, current] = await Promise.all([
          LNbits.api.request('GET', `/allowance/api/v1/allowance/${row.id}/occurrences`, wallet.inkey),
          LNbits.api.request('GET', `/allowance/api/v1/allowance/${row.id}`, wallet.inkey)
        ])
        if (this.historyDialog !== dialog || !dialog.show) return
        this.historyDialog.rows = history.data
        this.historyDialog.allowance = current.data
      } catch (error) {
        if (this.historyDialog !== dialog || !dialog.show) return
        this.historyDialog.error = true
        LNbits.utils.notifyApiError(error)
      } finally {
        if (this.historyDialog === dialog) dialog.loading = false
      }
    },
    paymentState(row) {
      if (row.pending_payment_hash) return 'Awaiting payment confirmation'
      if (!row.active) return 'Paused or finished'
      if (row.retry_after && row.retry_deadline && Date.parse(row.retry_deadline) > Date.now()) {
        return Date.parse(row.retry_after) > Date.now()
          ? `Retry scheduled for ${this.formatDatetime(row.retry_after)}` : 'Retry queued'
      }
      if (row.retry_after) return 'Automatic retries ended'
      if (row.last_error) return 'Scheduled · last payment failed'
      return 'Scheduled'
    },
    isUpcoming(row) {
      const allowance = this.historyDialog.allowance
      return Boolean(row && row.current && allowance && allowance.active && !allowance.pending_payment_hash &&
        row.scheduled_at * 1000 > Date.now() && !this.endsBefore(row))
    },
    endsBefore(row) {
      // An allowance is finished at its end date, so a later occurrence is never sent.
      const end = this.historyDialog.allowance && this.historyDialog.allowance.end_datetime
      return Boolean(row && row.current && end && Date.parse(end) < row.scheduled_at * 1000)
    },
    relativeTime(epochSeconds) {
      const minutes = Math.round((epochSeconds * 1000 - Date.now()) / 60000)
      if (minutes < 1) return 'in under a minute'
      if (minutes < 60) return `in ${minutes} minute${minutes === 1 ? '' : 's'}`
      const hours = Math.round(minutes / 60)
      if (hours < 48) return `in ${hours} hour${hours === 1 ? '' : 's'}`
      return `in ${Math.round(hours / 24)} days`
    },
    localZoneName(epochSeconds) {
      try {
        return new Intl.DateTimeFormat(this.userLocale, {timeZoneName: 'short'})
          .formatToParts(new Date(epochSeconds * 1000)).find(part => part.type === 'timeZoneName').value
      } catch (_) {
        return ''
      }
    },
    scheduleNote(row) {
      const zone = this.localZoneName(row.scheduled_at)
      const local = zone ? `your local time (${zone})` : 'your local time'
      return this.isUpcoming(row) ? `${this.relativeTime(row.scheduled_at)} · ${local}` : `Shown in ${local}`
    },
    currentDetails() {
      const allowance = this.historyDialog.allowance || {}
      return {amount: allowance.amount, currency: allowance.currency, lightning_address: allowance.lightning_address, memo: allowance.memo,
        kind: allowance.kind, sweep_wallet: allowance.sweep_wallet}
    },
    walletName(walletId) {
      const wallet = (this.g?.user?.wallets || []).find(wallet => wallet.id === walletId)
      return wallet ? wallet.name : 'another wallet'
    },
    recipientLabel(details) {
      if (!details) return ''
      return details.kind === 'sweep' ? `to wallet ${this.walletName(details.sweep_wallet)}` : details.lightning_address
    },
    describeDetails(details) {
      if (details.kind === 'sweep') {
        return `up to ${details.amount} sats ${this.recipientLabel(details)}` +
          (details.memo ? ` with the message "${details.memo}"` : ' with no message')
      }
      return `${details.amount} ${details.currency || 'sats'} to ${details.lightning_address}` +
        (details.memo ? ` with the message "${details.memo}"` : ' with no message')
    },
    occurrenceState(row) {
      if (this.isUpcoming(row)) return 'Next payment'
      if (this.endsBefore(row)) return 'Not sent · allowance ends first'
      if (row.current) return this.paymentState(this.historyDialog.allowance)
      const paid = this.historyDialog.allowance?.kind === 'sweep' ? 'Swept' : 'Paid'
      return {succeeded: paid, failed: 'Failed — automatic retries ended', skipped: 'Skipped', empty: 'Nothing to sweep'}[row.outcome] || row.outcome
    },
    allTimezones() {
      let zones = []
      try {
        zones = Intl.supportedValuesOf('timeZone')
      } catch (_) {
        zones = []
      }
      const current = this.formDialog.data.timezone_name
      return [...new Set(['UTC', ...zones, ...(current ? [current] : [])])]
    },
    filterTimezones(value, update) {
      update(() => {
        const needle = (value || '').toLowerCase().replace(/ /g, '_')
        this.timezoneChoices = this.allTimezones().filter(zone => zone.toLowerCase().includes(needle))
      })
    },
    compactOccurrenceState(row) {
      const label = this.occurrenceState(row)
      if (label.startsWith('Retry scheduled for')) return 'Retry scheduled'
      if (row.outcome === 'failed') return 'Failed'
      return label
    },
    occurrenceColor(row) {
      const label = this.compactOccurrenceState(row)
      if (row.outcome === 'succeeded') return 'positive'
      if (row.outcome === 'failed' || label === 'Automatic retries ended') return 'negative'
      if (label.startsWith('Retry') || label === 'Awaiting payment confirmation') return 'warning'
      if (label === 'Next payment') return 'info'
      return 'grey'
    },
    occurrenceActionLabel(row) {
      return row.outcome === 'skipped' ? 'Pay this skipped occurrence' : 'Retry this payment'
    },
    confirmRetry(row) {
      const allowance = this.historyDialog.allowance
      if (!row.can_retry || !row.details || this.retryRequestBusy) return
      const scheduled = this.formatDatetime(new Date(row.scheduled_at * 1000).toISOString())
      const skipped = row.outcome === 'skipped'
      const action = this.occurrenceActionLabel(row)
      const changed = Boolean(row.details_changed)
      const details = changed ? this.currentDetails() : row.details
      Quasar.Dialog.create({
        title: skipped ? 'Pay this skipped occurrence?' : 'Retry this payment?',
        message: `Pay ${this.describeDetails(details)} for the payment scheduled ${scheduled}? ${changed ? `The allowance has been edited since: this payment was scheduled as ${this.describeDetails(row.details)}. The current details above are used. ` : ''}${skipped ? 'This pays only this skipped occurrence. Confirm only if you have not already paid it separately.' : 'This explicitly retries this one payment.'} The regular schedule is preserved; other missed payments stay skipped. Fiat amounts use the rate when the payment is attempted.`,
        cancel: true, persistent: true, ok: {label: action, color: 'primary'}
      }).onOk(async () => {
        const wallet = this.g.user.wallets.find(wallet => wallet.id === allowance.wallet)
        if (!wallet || this.retryRequestBusy) return
        this.retryRequestBusy = true
        try {
          const response = await LNbits.api.request('POST', `/allowance/api/v1/allowance/${allowance.id}/retry`, wallet.adminkey, {
            scheduled_at: row.scheduled_at, revision: allowance.revision, confirmed: true, use_current_details: changed
          })
          Quasar.Notify.create({type: 'positive', message: response.data.message})
          this.getAllowances()
          await this.showHistory(allowance, row.id)
        } catch (error) {
          LNbits.utils.notifyApiError(error)
          await this.showHistory(allowance, row.id)
        } finally {
          this.retryRequestBusy = false
        }
      })
    },
    canCancelRetry(row) {
      const allowance = this.historyDialog.allowance
      return Boolean(row && row.current && allowance && allowance.retry_resume_date && !allowance.pending_payment_hash &&
        row.scheduled_at === Math.floor(Date.parse(allowance.next_payment_date) / 1000))
    },
    confirmCancelRetry(row) {
      const allowance = this.historyDialog.allowance
      if (!this.canCancelRetry(row) || this.retryRequestBusy) return
      const regularDue = allowance.active && Date.parse(allowance.retry_resume_date) <= Date.now()
      Quasar.Dialog.create({
        title: 'Cancel this retry?',
        message: 'No further attempts are made for this payment and nothing is sent for it. It stays recorded as not paid, the regular schedule is preserved, and the allowance can be edited again.' +
          (regularDue ? ` The regular payment scheduled ${this.formatDatetime(allowance.retry_resume_date)} is already due and will be attempted straight away with the current payment details. Pause the allowance first if those need changing.` : ''),
        cancel: {label: 'Keep retrying', flat: true}, persistent: true, ok: {label: 'Cancel retry', color: 'negative'}
      }).onOk(async () => {
        const wallet = this.g.user.wallets.find(wallet => wallet.id === allowance.wallet)
        if (!wallet || this.retryRequestBusy) return
        this.retryRequestBusy = true
        try {
          const response = await LNbits.api.request('POST', `/allowance/api/v1/allowance/${allowance.id}/retry/cancel`, wallet.adminkey, {scheduled_at: row.scheduled_at, revision: allowance.revision})
          Quasar.Notify.create({type: 'positive', message: response.data.message})
          this.getAllowances()
          await this.showHistory(allowance)
        } catch (error) {
          LNbits.utils.notifyApiError(error)
          await this.showHistory(allowance, row.id)
        } finally {
          this.retryRequestBusy = false
        }
      })
    },
    getAllowances() {
      this.loadHealth()

      this.allowanceTable.loading = true
      
      const wallet = this.g.user.wallets[0]
      if (!wallet) {

        this.allowanceTable.loading = false
        return
      }
      
      LNbits.api
        .request(
          'GET',
          '/allowance/api/v1/allowance',
          wallet.adminkey
        )
        .then(response => {

          this.allowances = response.data
        })
        .catch(err => {

          LNbits.utils.notifyApiError(err)
        })
        .finally(() => {
          this.allowanceTable.loading = false
        })
    },
    closeFormDialog() {
      this.formDialog.show = false
      this.formDialog.data = {}
    },
    openCreateDialog() {
      // QDate/QTime hold "YYYY-MM-DD HH:mm" wall-clock text in the schedule's time zone
      // Default to 5 minutes in the future to ensure first payment is made
      const fiveMinutesFromNow = new Date(Date.now() + 5 * 60 * 1000)
      const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
      const defaultStart = this.dateToWall(fiveMinutesFromNow, zone)
      this.formDialog.data = {
        kind: 'payment',
        memo: '',
        wallet: this.g.user.wallets[0].id,
        sweep_wallet: null,
        sweep_protect_minutes: 0,
        currency: 'sats',
        frequency_type: 'weekly',
        timezone_name: zone,
        active: true,
        start_datetime: defaultStart
      }
      this.timezoneChoices = this.allTimezones()
      this.formDialog.show = true

    },
    saveAllowance(event) {
      if (event) {
        event.preventDefault()
      }

      if (!this.formDialog.show) {

        return
      }
      
      const errors = []
      const sweep = this.formDialog.data.kind === 'sweep'
      if (!this.formDialog.data.name) errors.push('Description is required')
      if (!this.formDialog.data.wallet) errors.push('Wallet is required')
      if (sweep) {
        if (!this.formDialog.data.sweep_wallet) errors.push('Choose the wallet to sweep into')
        if (this.formDialog.data.sweep_wallet === this.formDialog.data.wallet) errors.push('Sweep into a different wallet')
        const minutes = this.formDialog.data.sweep_protect_minutes
        if (!Number.isInteger(minutes) || minutes < 0 || minutes > 10080) errors.push('Minutes to leave must be a whole number from 0 to 10080')
        if (!Number.isInteger(this.formDialog.data.amount)) errors.push('The sweep limit must be whole sats')
      } else if (!this.formDialog.data.lightning_address) {
        errors.push('Lightning address is required')
      }
      if (!this.formDialog.data.timezone_name) errors.push('Time zone is required')
      if (!this.formDialog.data.amount || this.formDialog.data.amount <= 0) errors.push('Amount must be greater than 0')
      if (!this.formDialog.data.frequency_type) errors.push('Frequency is required')
      if (!this.formDialog.data.start_datetime) errors.push('Start date & time is required')

      if (!this.formDialog.data.id && this.formDialog.data.start_datetime) {
        const startDate = this.wallToDate(this.formDialog.data.start_datetime)
        const now = new Date()
        const oneMinuteFromNow = new Date(now.getTime() + 60 * 1000)
        if (startDate < oneMinuteFromNow) {
          errors.push('Start date & time must be at least 1 minute in the future.')
        }
      }

      if (this.formDialog.data.end_datetime && this.formDialog.data.start_datetime) {
        const startDate = this.wallToDate(this.formDialog.data.start_datetime)
        const endDate = this.wallToDate(this.formDialog.data.end_datetime)
        if (endDate <= startDate) {
          errors.push('End date must be after start date')
        }
      }

      if (this.formDialog.data.active && this.formDialog.data.end_datetime) {
        const endDate = this.wallToDate(this.formDialog.data.end_datetime)
        const now = new Date()
        if (endDate < now) {
          errors.push('Cannot activate allowance: end date is in the past')
        }
      }

      if (errors.length > 0) {

        this.$q.notify({
          type: 'negative',
          message: 'Validation failed: ' + errors.join(', '),
          timeout: 5000,
          position: 'top'
        })
        return
      }

      const wallet = _.findWhere(this.g.user.wallets, {
        id: this.formDialog.data.wallet
      })

      if (!wallet) {

        LNbits.utils.notifyApiError('No wallet selected')
        return
      }

      const data = _.clone(this.formDialog.data)
      

      // Don't convert currency amounts here - conversion happens at payment time
      let amount = parseFloat(data.amount) || 0

      if (!data.currency || data.currency === 'sats' || data.currency === 'satoshis') {
        amount = Math.round(amount)
      }

      const backendData = {
        id: data.id,
        revision: data.revision,
        name: data.name,  // Keep name field as expected by backend
        memo: data.memo ?? '',
        wallet: data.wallet,
        amount: amount,  // Store the original amount (0.02 for GBP, 10 for sats)
        currency: data.currency || 'sats',
        active: Boolean(data.active),  // Ensure boolean type
        end_datetime: data.end_datetime ? this.wallToDate(data.end_datetime).toISOString() : null
      }
      if (data.kind === 'sweep') {
        // A sweep pays another wallet of this account: no Lightning address, sats only.
        backendData.currency = 'sats'
        backendData.sweep_wallet = data.sweep_wallet
        backendData.sweep_protect_minutes = data.sweep_protect_minutes
      } else {
        backendData.lightning_address = data.lightning_address
      }

      // Only include type, start_datetime, frequency_type and time zone when
      // creating (not updating). These fields are locked after creation
      if (!data.id) {
        backendData.kind = data.kind || 'payment'
        backendData.frequency_type = data.frequency_type
        backendData.timezone_name = data.timezone_name
        backendData.start_datetime = data.start_datetime ? this.wallToDate(data.start_datetime).toISOString() : new Date().toISOString()
      }

      if (backendData.id) {

        this.updateAllowance(wallet, backendData)
      } else {

        this.createAllowance(wallet, backendData)
      }
    },
    createAllowance(wallet, data) {

      this.formDialog.loading = true

      LNbits.api
        .request('POST', '/allowance/api/v1/allowance', wallet.adminkey, data)
        .then(response => {
          this.getAllowances()
          this.formDialog.show = false
          this.resetFormData()
          this.$q.notify({
            type: 'positive',
            message: 'Allowance created successfully'
          })
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
        })
        .finally(() => {
          this.formDialog.loading = false
        })
    },
    updateAllowance(wallet, data) {
      this.formDialog.loading = true
      LNbits.api
        .request('PUT', '/allowance/api/v1/allowance/' + data.id, wallet.adminkey, data)
        .then(response => {
          this.getAllowances()
          this.formDialog.show = false
          this.resetFormData()
          this.$q.notify({
            type: 'positive',
            message: 'Allowance updated successfully'
          })
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
        })
        .finally(() => {
          this.formDialog.loading = false
        })
    },
    resetFormData() {
      this.formDialog = {
        show: false,
        loading: false,
        data: {}
      }
    },
    reconcileAllowance(row) {
      const wallet = this.g.user.wallets.find(wallet => wallet.id === row.wallet)
      if (!wallet) return
      return LNbits.api.request('POST', `/allowance/api/v1/allowance/${row.id}/reconcile`, wallet.adminkey)
        .then(response => {
          Quasar.Notify.create({type: response.data.pending ? 'warning' : response.data.success === false ? 'negative' : 'positive', message: response.data.message})
          this.getAllowances()
          if (this.historyDialog.show && this.historyDialog.allowance?.id === row.id) return this.showHistory(row, this.historyDialog.selectedId)
        })
        .catch(LNbits.utils.notifyApiError)
    },
    editFromHistory() {
      const row = this.historyDialog.allowance
      this.historyDialog.show = false
      this.openUpdateDialog(row)
    },
    openUpdateDialog(row) {

      this.formDialog.data = {}

      const clonedData = JSON.parse(JSON.stringify(row))

      this.formDialog.data = {
        id: clonedData.id,
        revision: clonedData.revision,
        kind: clonedData.kind || 'payment',
        name: clonedData.name,
        wallet: clonedData.wallet,
        sweep_wallet: clonedData.sweep_wallet || null,
        sweep_protect_minutes: clonedData.sweep_protect_minutes || 0,
        lightning_address: clonedData.lightning_address,
        amount: clonedData.amount,  // Amount is already in the correct format (0.02 for GBP, 10 for sats)
        currency: clonedData.currency,
        frequency_type: clonedData.frequency_type,
        start_datetime: clonedData.start_datetime, // Add missing start_datetime
        next_payment_date: clonedData.next_payment_date,
        memo: clonedData.memo ?? '',
        timezone_name: clonedData.timezone_name || 'UTC',
        end_datetime: clonedData.end_datetime
      }

      // Convert datetime fields from UTC (API) to wall-clock text in the
      // schedule's time zone, as QDate/QTime show them ("YYYY-MM-DD HH:mm")
      if (this.formDialog.data.start_datetime) {
        if (typeof this.formDialog.data.start_datetime === 'string') {
          const utcDate = new Date(this.formDialog.data.start_datetime)
          this.formDialog.data.start_datetime = this.dateToWall(utcDate)

        }
      }

      if (this.formDialog.data.end_datetime) {
        if (typeof this.formDialog.data.end_datetime === 'string') {
          const utcDate = new Date(this.formDialog.data.end_datetime)
          this.formDialog.data.end_datetime = this.dateToWall(utcDate)

        }
      }
      
      const originalActive = row.active

      let activeValue = false  // Default to false if not set

      if (originalActive !== null && originalActive !== undefined) {
        if (typeof originalActive === 'boolean') {
          activeValue = originalActive
        } else if (typeof originalActive === 'number') {
          activeValue = originalActive !== 0
        } else if (typeof originalActive === 'string') {
          activeValue = originalActive.toLowerCase() === 'true' || originalActive === '1'
        } else {
          activeValue = Boolean(originalActive)
        }
      }
      
      this.$set ? this.$set(this.formDialog.data, 'active', activeValue) : (this.formDialog.data.active = activeValue)

      this.formDialog.show = true
      
      this.$nextTick(() => {

        this.$forceUpdate()
      })
    },
    deleteAllowance(id) {
      const allowance = _.findWhere(this.allowances, {id: id})
      if (!allowance) return
      
      LNbits.utils
        .confirmDialog('Are you sure you want to delete this allowance?')
        .onOk(() => {
          const wallet = _.findWhere(this.g.user.wallets, {id: allowance.wallet})
          if (!wallet) return
          
          LNbits.api
            .request(
              'DELETE',
              '/allowance/api/v1/allowance/' + id,
              wallet.adminkey
            )
            .then(() => {
              this.allowances = _.reject(this.allowances, obj => obj.id == id)
              this.$q.notify({
                type: 'positive',
                message: 'Allowance deleted successfully!'
              })
            })
            .catch(err => {
              LNbits.utils.notifyApiError(err)
            })
        })
    },
    exportCSV() {
      LNbits.utils.exportCSV(this.allowanceTable.columns, this.allowances, 'allowances')
    },
    copyText(text) {
      navigator.clipboard.writeText(text)
      this.$q.notify({message: 'Copied to clipboard', type: 'positive'})
    },
    updateFiatRate(currency) {
      if (currency && currency !== 'sats' && currency !== 'satoshis') {
        LNbits.api
          .request('GET', '/api/v1/rate/' + currency, null)
          .then(response => {
            let rates = _.clone(this.fiatRates)
            rates[currency] = response.data.rate
            this.fiatRates = rates

          })
          .catch(err => {

          })
      }
    },
    toggleActive() {

      this.formDialog.data.active = !this.formDialog.data.active

      this.$forceUpdate()
    },
    formatErrorTime(timestamp) {
      if (!timestamp) return ''

      let date

      if (typeof timestamp === 'string') {
        date = new Date(timestamp)

        if (isNaN(date.getTime())) {
          const ts = parseInt(timestamp)
          if (!isNaN(ts) && ts > 0) {
            date = new Date(ts * 1000)
          }
        }
      } else if (typeof timestamp === 'number') {
        date = new Date(timestamp * 1000)
      } else {
        return 'Invalid datetime'
      }

      if (!date || isNaN(date.getTime())) return 'Invalid datetime'

      const now = new Date()
      const diff = now - date

      const minutes = Math.floor(diff / 60000)
      const hours = Math.floor(diff / 3600000)
      const days = Math.floor(diff / 86400000)

      if (minutes < 1) return 'Just now'
      if (minutes < 60) return `${minutes} minute${minutes !== 1 ? 's' : ''} ago`
      if (hours < 24) return `${hours} hour${hours !== 1 ? 's' : ''} ago`
      if (days < 7) return `${days} day${days !== 1 ? 's' : ''} ago`

      return date.toLocaleString(this.userLocale, {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit'
      })
    },
    toLocalDatetimeString(date) {
      // Convert a Date object to YYYY-MM-DDTHH:MM format in local timezone
      // toISOString() gives UTC, but we can offset to local time first
      const offset = date.getTimezoneOffset() * 60000 // offset in milliseconds
      const localDate = new Date(date.getTime() - offset)
      return localDate.toISOString().slice(0, 16) // "YYYY-MM-DDTHH:mm"
    },
    zoneOffsetMs(epochMs, zone) {
      // How far the zone's wall clock is ahead of UTC at this instant.
      const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
        timeZone: zone, hourCycle: 'h23', year: 'numeric', month: '2-digit',
        day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit'
      }).formatToParts(new Date(epochMs)).map(part => [part.type, part.value]))
      const wall = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second)
      return wall - Math.floor(epochMs / 1000) * 1000
    },
    wallToDate(wall, zone = this.formDialog.data.timezone_name || 'UTC') {
      // "YYYY-MM-DD HH:mm" as a wall-clock time in the schedule's time zone.
      const match = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/.exec(wall || '')
      if (!match) return new Date(NaN)
      const asUtc = Date.UTC(+match[1], +match[2] - 1, +match[3], +match[4], +match[5])
      const day = 12 * 3600 * 1000
      const before = asUtc - this.zoneOffsetMs(asUtc - day, zone)
      const after = asUtc - this.zoneOffsetMs(asUtc + day, zone)
      const target = match[0].replace('T', ' ')
      // A repeated autumn time is its first occurrence and a skipped spring time
      // moves forward by the gap, as the server schedules them.
      const valid = [before, after].filter(epoch => this.dateToWall(new Date(epoch), zone) === target)
      return new Date(valid.length ? Math.min(...valid) : before)
    },
    dateToWall(date, zone = this.formDialog.data.timezone_name || 'UTC') {
      const shifted = new Date(date.getTime() + this.zoneOffsetMs(date.getTime(), zone))
      return shifted.toISOString().slice(0, 16).replace('T', ' ')
    },
    toQuasarDatetimeString(date) {
      const offset = date.getTimezoneOffset() * 60000 // offset in milliseconds
      const localDate = new Date(date.getTime() - offset)
      const isoString = localDate.toISOString() // "YYYY-MM-DDTHH:mm:ss.sssZ"
      return isoString.slice(0, 16).replace('T', ' ')
    },
    formatDatetime(timestamp) {
      if (!timestamp) return ''

      const date = new Date(timestamp)
      if (!date || isNaN(date.getTime())) return 'Invalid datetime'

      return date.toLocaleString(this.userLocale, {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit'
      })
    },
    formatDatetimeForDisplay(datetimeString) {
      if (!datetimeString) return ''

      const date = new Date(datetimeString.replace(' ', 'T'))
      if (!date || isNaN(date.getTime())) return ''

      return date.toLocaleString(this.userLocale, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false
      })
    },
    calculateNextPaymentDate(startDate, frequencyType) {
      const date = new Date(startDate.replace(' ', 'T'))

      switch (frequencyType) {
        case 'minutely':
          date.setMinutes(date.getMinutes() + 1)
          break
        case 'hourly':
          date.setHours(date.getHours() + 1)
          break
        case 'weekly':
          date.setDate(date.getDate() + 7)
          break
        case 'monthly':
          date.setMonth(date.getMonth() + 1)
          break
        case 'yearly':
          date.setFullYear(date.getFullYear() + 1)
          break
        default:
          date.setDate(date.getDate() + 7) // Default to weekly
      }

      return date.toISOString()
    },
    loadCurrencies() {

      LNbits.api
        .request('GET', '/api/v1/currencies')
        .then(response => {

          this.currencies = ['sats', ...response.data]
        })
        .catch(err => {

          if (this.g?.user?.wallets?.[0]?.inkey) {
            LNbits.api
              .request('GET', '/api/v1/currencies', this.g.user.wallets[0].inkey)
              .then(response => {

                this.currencies = ['sats', ...response.data]
              })
              .catch(authErr => {

                this.currencies = ['sats', 'USD', 'EUR']
              })
          } else {

            this.currencies = ['sats', 'USD', 'EUR']
          }
        })
    },
    isDateInFuture(date) {
      // date format: "YYYY/MM/DD" (QDate format)
      const selectedDate = new Date(date)
      const today = new Date()
      today.setHours(0, 0, 0, 0) // Reset to start of day
      selectedDate.setHours(0, 0, 0, 0)
      return selectedDate >= today
    },
    getTodayDateString() {
      const today = new Date()
      const year = today.getFullYear()
      const month = String(today.getMonth() + 1).padStart(2, '0')
      const day = String(today.getDate()).padStart(2, '0')
      return `${year}/${month}/${day}`
    }
  },
  computed: {
    isSweep() {
      return this.formDialog.data.kind === 'sweep'
    },
    sweepDestinations() {
      return (this.g?.user?.wallets || []).filter(wallet => wallet.id !== this.formDialog.data.wallet)
    },
    selectedHistoryPayment() {
      return this.historyDialog.rows.find(row => row.id === this.historyDialog.selectedId) || null
    },
    isEndDateInPast() {
      if (!this.formDialog.data.end_datetime || this.formDialog.data.end_datetime === '') {
        return false
      }
      const endDate = this.wallToDate(this.formDialog.data.end_datetime)
      const now = new Date()
      return endDate < now
    },
    formattedStartDatetime() {
      if (!this.formDialog.data.start_datetime || this.formDialog.data.start_datetime === '') return ''
      return this.formDialog.data.start_datetime
    },
    formattedEndDatetime() {
      if (!this.formDialog.data.end_datetime || this.formDialog.data.end_datetime === '') return ''
      return this.formDialog.data.end_datetime
    }
  },
  watch: {
    'formDialog.data.wallet': function(newVal) {
      if (newVal && this.formDialog.data.sweep_wallet === newVal) {
        this.formDialog.data.sweep_wallet = null
      }
    },
    'formDialog.data.currency': function(newVal) {
      if (newVal) {
        this.updateFiatRate(newVal)
      }
    },
    'formDialog.data.end_datetime': function(newVal) {
      if (newVal && newVal.trim() !== '') {
        const endDate = this.wallToDate(newVal)
        const now = new Date()
        if (endDate < now) {

          this.formDialog.data.active = false
        }
      }
    }
  },
  beforeUnmount() {
    clearInterval(this.healthTimer)
  },
  created() {
    this.healthTimer = setInterval(() => this.loadHealth(), 60000)
    if (this.g?.user?.wallets?.length) {
      this.getAllowances()
      this.loadCurrencies()
    } else {
      setTimeout(() => {
        if (this.g?.user?.wallets?.length) {
          this.getAllowances()
          this.loadCurrencies()
        } else {

          this.currencies = ['sats', 'USD', 'EUR']
        }
      }, 1000)
    }
  }
})